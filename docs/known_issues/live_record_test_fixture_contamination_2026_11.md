# Test fixtures and frozen values in the live record (2026-11-25)

**Status: measured, not cleaned.** Found while checking what the platform's own record can be trusted
for. `python scripts/audit_synthetic_data_leftovers.py` (READ-ONLY) now reports it as sections 5-8.
Nothing was deleted or repaired; cleanup is a separate, explicit step.

## What the live data showed (snapshot of 2026-11-25 20:51 UTC)

- `risk_gate_blocks.jsonl`: 23,991 lines. `strategy_id` `test` 4,423, `test_strategy` 172, `mcp-agent`
  373 (AAPL $50,000 against $1,000 equity); 5,147 lines stamped 2024-01, before the platform existed.
  Unit tests wrote into the live `OUTPUT_DIR` log (the `OUTPUT_DIR` isolation of 2026-10 came later;
  see `output_dir_test_contamination_2026_10.md`).
- `output/history/state_snapshot_*.json`: `vix == 20.26` in every daily snapshot 2026-09-28..11-17 while
  FRED `VIXCLS` ranged 14.2-28.2 (a frozen macro value, so anything reading the snapshot saw a flat VIX);
  `market_regime` `UNKNOWN` until 11-16; one 10-21 snapshot had `vix=15.0` (the `DataEngine` placeholder)
  with `macro_kill_switch` true.
- `macro_history`: 2 rows with `source='test'`.
- `forecast_errors`: about 15 duplicate rows per symbol/model/horizon/day in Jul-Aug 2026.

## The counted rules (sections 5-8)

| Section | Rule | Confidence |
|---|---|---|
| 5 risk gate log | `strategy_id` in the test set (`test`, `test_strategy`, `mcp-agent`, test-prefixed ids) | high |
| 5 | `ts` before `--lifetime-start` (2026-06-01) or in the future | high |
| 5 | reason ends `of $1,000 equity)` (the unit-test equity fixture) | medium |
| 5 | unparseable `ts` | low |
| 6 snapshots | one macro value identical across >= 5 consecutive snapshot dates while the `macro_history` value *known on each of those dates* (publication lag applied: 1 day for the daily series, 35 days for monthly SAHMREALTIME) changed; a monthly series must also be flat across >= 31 days (one release cycle), shorter runs are reported as `runs_shorter_than_release_cycle`, not flagged. Mapped series (`vix`/VIXCLS, `yield_curve`/T10Y2Y, `sahm_rule`/SAHMREALTIME, `high_yield_oas`/BAMLH0A0HYM2) | high |
| 6 | `market_regime == 'UNKNOWN'` | medium |
| 7 DB | `lower(source) = 'test'` in any table with a `source` column | high |
| 8 forecasts | median rows per (symbol, model, horizon, ET day of `forecast_ts`) > 2 in a month; p95 and max rows per key are printed per month and overall, because a median can hide heavy duplication on a minority of keys | high |

A line that matches several section-5 rules counts once in `suspect_lines`. These are informational
only and never counted as suspect: on-the-hour risk-gate timestamps (real hourly cycles produce them),
exact 00:00:00/12:00:00 timestamps in other tables, a frozen run where FRED was also flat, and a
frozen run with under two FRED points (unverifiable).

Each section reports a **no-flag-after date** (JSON keys `no_flag_after_date` / `no_flag_after_month`; the old `earliest_clean_*` keys carry the same value): the day after the latest suspect timestamp that is
inside the platform's lifetime. A fixture line stamped 2024 says nothing about when it was written,
so it cannot move that date; the report also gives the latest suspect line's position in the file. It means "nothing flagged from here on", not "proven clean": for section 6 a run needs `--frozen-min-run` snapshot dates, so the last min_run-1 dates cannot be judged (`unjudgeable_from`, `unjudgeable_tail_dates`), and section 8's median rule can miss a minority of heavily duplicated keys (see p95/max).

## How to use

```
python scripts/audit_synthetic_data_leftovers.py [--frozen-min-run 5] [--lifetime-start 2026-06-01] \
    [--log-dir DIR] [--out /path/manifest.json] [--json]
```

`--out` writes the same JSON as `--json` to a path the operator chooses; it is the only thing the
script writes. Use the earliest clean dates to bound any analysis that reads these stores (e.g.
exclude pre-clean dates from VIX/regime-conditioned statistics, and dedupe `forecast_errors` by key
before scoring forecasts).
