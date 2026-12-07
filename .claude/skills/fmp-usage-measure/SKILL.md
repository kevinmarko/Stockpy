---
name: fmp-usage-measure
description: >-
  Measure what one Stockpy daemon cycle downloads from FMP, per endpoint, from
  the local byte ledger, compare it with a baseline cycle, and spot double
  pulls (the same symbol fetched twice, or two callers for one endpoint). Use
  after any PR that changes FMP fetching or caching is deployed, when the
  operator asks "how much are we downloading", "did the fix cut the
  bandwidth", "are we double pulling", about the FMP plan or its bandwidth
  limit, before proposing a new FMP data feed (know the current cost first),
  or when a cycle seems slow on data. Read-only: it never calls FMP.
---

# Measure FMP usage per cycle

The operator pays for FMP by plan, and its bandwidth limit is what bites. The
standing rule is **once history is stored, only fetch what changed; never pull
the same thing twice**. This skill shows whether a cycle follows it.

Every FMP request the platform makes is written to the byte ledger,
`~/.stockpy_local/fmp_usage/ledger.db` on the Mac, table `requests`: `ts`
(unix seconds), `path` (endpoint), `bytes`, `symbol`, `from_date`, `to_date`,
`caller` (`module:function`), plus `status`, `kind`, `label`, `job_id`. The
`symbol`/`from_date`/`to_date`/`caller` columns only exist from 2026-12-01
10:00 ET on; older rows have them NULL. `elapsed_ms` (the HTTP round trip,
send to body received, measured after the throttle wait) exists from the
deploy after 2026-12-07; older rows, and rows a process still on older code
writes, have it NULL.

## 1. Pick the window

The daemon runs hourly (04:00–20:00 ET weekdays); each cycle ends with a log
line `Daemon memory (after run <id>)` in `~/.stockpy_local/logs/investyo.log`.
`--last-cycle` takes the span between the last two such lines (each +30 s).
That span also includes the hour's background traffic between cycles
(market-hours polls, the Pilots API pricing open positions), which is real
cost too. For a cycle alone, pass `--start`/`--end` in ET from the log.

A cycle right after a daemon restart is **cold** (in-process caches empty)
and downloads far more than a warm one. Compare warm with warm.

## 2. Run it (on the Mac, read-only)

```bash
.venv/bin/python .claude/skills/fmp-usage-measure/scripts/cycle_usage.py --last-cycle \
    --compare "2026-12-01 11:05" "2026-12-01 11:23"
```

It prints, for the window: calls, KB and distinct symbols per endpoint
(largest first); the callers of the five largest endpoints; the HTTP round
trip per endpoint (measured rows / all rows, p50, p90, max ms; "not measured"
when no row carries `elapsed_ms`, never 0); and every
endpoint+symbol+date-range fetched more than once. With `--compare` it adds
the baseline window and a before → after table.

Reference points measured on 2026-12-01 (use them as baselines, re-measure
after big changes):

| Cycle | Calls | KB | Note |
|---|---|---|---|
| 11:08 ET | 1,107 | 4,378 | after FMP PRs 3/4, before PR 5 |
| 11:23–12:18 ET span | 865 | 1,377 | warm; news 235 calls / 461 KB |
| before PR 3 | — | ~17,000 | full re-downloads each cycle |

## 3. Read it honestly

- **Two callers on one endpoint is not automatically a bug.** Check whether
  they need different data (a quote for scoring vs. a quote for marking an
  open position minutes later) or the same data twice. The second case is a
  double pull: the fix is a shared per-cycle cache, not dropping a caller.
- **A repeated symbol can be a legitimate retry** after an error status.
  Check `status` for those rows before calling it waste.
- **`symbol` is NULL for batched endpoints** (e.g. the news stream takes up to
  25 symbols per request), so "symbols = 0" there is expected.
- **Bytes, not calls, are the plan's limit.** A 200-call endpoint at 1 KB
  each matters less than 5 calls of 40 KB.
- Never estimate a number the ledger can give you; if the window is empty,
  say so (wrong window, or the ledger stopped recording) instead of
  reporting zero usage.

## 4. Report

Give the operator a before/after table for the endpoints that moved, the
total, and each suspected double pull with its callers and file:function.
Open follow-ups for real double pulls; don't fix them in the same breath
without a plan (fetching is runtime code: plan, branch, PR, tests).

Known open items (2026-12-01): quotes are fetched by `engine.advisory:evaluate`,
`pilots.price_provider:_fetch_latest_prices` and `data_engine:_fetch_one` in
the same hour (~45 symbols twice); `exchange-market-hours` is polled by
several processes; a possible `profile` double pull.

Related: `docs/FMP_INTEGRATION.md` (the FMP data layer and each PR's change),
`python -m data.fmp_usage` (the plan-level usage status).
