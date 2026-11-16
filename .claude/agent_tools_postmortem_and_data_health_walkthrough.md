# Agent tools: trade post-mortem + data-health report — Walkthrough

Branch `agent-tools-postmortem-and-data-health`. Plan:
`.claude/agent_tools_postmortem_and_data_health_implementation_plan.md`. Measurement/observability
of existing behavior (allowed under the step 7 freeze, operator-approved in chat). Nothing changes
what the pipeline trades, sizes or gates.

## What changed

| File | Change |
|---|---|
| `observability/trade_postmortem.py` (new) | `python -m observability.trade_postmortem [--trade-id N \| --symbol X \| --last N] [--aggregate] [--strategy main_pipeline\|all] [--json]` |
| `observability/data_health.py` (new) | `python -m observability.data_health [--json]` |
| `data/fmp_client.py` | `_mark_endpoint_dead` also merges `{endpoint: {reason, first_latched_at, last_latched_at, pid}}` into `OUTPUT_DIR/fmp_plan_skips.json` (temp + `os.replace`, module lock, never raises). No change to requests, latching, breaker or return values. |
| `tests/test_trade_postmortem.py`, `tests/test_data_health.py` (new); `tests/test_fmp_client.py` (+`TestPlanSkipPersistence`, 7 tests) | fixture data only |
| `docs/architecture/observability-and-apis.md`, `docs/RUNBOOK.md` (§3.16 + FMP troubleshooting), `docs/FMP_INTEGRATION.md` §2 | docs |
| `docs/settings_field_census.{json,md}`, `docs/settings_liveness.json` | regenerated (`--write`); the census walks every production file, so two new modules change the file counts |

## Where each value comes from (found, not assumed)

- Ledger: `PaperAccountStore(readonly=True).get_full_closed_trades()` (readonly engine via `db_config`).
- Entry decision: `paper_entry_snapshots.key_indicators_json` (`execution/trade_context.py::build_entry_context`).
  Rows before 2026-10-09 have no snapshot -> `unavailable`.
- Exit decision: `paper_closed_trades.exit_context_json` (+ fill vs `price_at_decision`).
- Regime: the two decision records, and the newest `OUTPUT_DIR/history/state_snapshot_*.json` at or
  before the event (never after; > 72 h -> unavailable). The entry cycle's own snapshot is written
  after its orders, so the one used is the previous cycle's (its age is printed).
- MFE/MAE: not in any table. The daemon logs `{"metric": "post_trade_evaluation", ...}` every cycle
  for closed `TransactionsStore` trades (bridged paper trades); the record has no symbol, so the join
  is (entry price within 1e-6 rel., UTC entry date, UTC exit date). No match or conflicting payloads
  -> unavailable. Only as far back as the retained rotated logs.
- `queue_sources/*.json` and `execution_queue.json` are current-cycle only (overwritten), so they are
  not used as a historical decision record.
- Data health: log rules in `observability/data_health.py::LOG_RULES` (sources listed in the code),
  `fmp_plan_skips.json`, `daemon.json`, `state_snapshot.json.macro_kill_switch`, `dead_letter.json`,
  file mtimes. `MacroEconomicDTO.data_unavailable` is not persisted or logged; `killSwitch` is forced
  True when it is set, so `macro_kill_switch: false` in the snapshot proves it was not set, and `true`
  is reported as ambiguous.

## Honesty / fail-closed

- Every missing piece is `{"status": "unavailable", "reason": ...}` (post-mortem) or `unknown`
  (data health). Data-health status words: `degraded`, `no_degradation_logged` (source read, nothing
  found; not a health guarantee), `unknown`; overall `degraded` > `unknown` > `no_degradation_detected`.
  The word "healthy" never appears (a test asserts it).
- Empty ledger -> aggregate stats `None`, never 0. Excluded trades (`EXCLUDED_TRADES`) are labelled and
  never aggregated. Helpers are imported from `scripts/feature_freeze_status.py`, not copied.
- Both CLIs exit 1 with an explicit unavailable/unknown JSON if collection itself raises.
- The plan-skip writer never raises (unwritable path, corrupt file tested) and is not reached by a
  non-plan 402 or a 429 (tested). Synthetic-data gate: the record is a real FMP HTTP answer that does
  not depend on the cycle's market data, i.e. the "real vendor data" class the gate keeps; the client
  has no cycle context. Tests: conftest already redirects `OUTPUT_DIR`; the new tests also point
  `_fmp_plan_skips_path_override` at `tmp_path`. Confirmed after the test runs:
  `~/.stockpy_local/output/fmp_plan_skips.json` does not exist (no test leaked into the real dir).

## Verification (run this session)

```
$ /Users/kevinlee/Stockpy-live/.venv/bin/python -m pytest tests/test_trade_postmortem.py tests/test_data_health.py tests/test_fmp_client*.py tests/test_no_missing_call_timeouts.py -q
121 passed in 17.77s

$ ... -m pytest tests/test_trade_postmortem.py tests/test_data_health.py tests/test_fmp_client*.py tests/test_no_missing_call_timeouts.py tests/test_feature_freeze_status.py tests/test_settings_liveness.py tests/test_measure_settings_census.py tests/test_observability_telemetry.py -q
228 passed in 27.98s

$ ... -m ruff check . --select=F821,F822,F823,E9
All checks passed!
```

Before the census/liveness regeneration, `tests/test_measure_settings_census.py` (2) and
`tests/test_settings_liveness.py` (1) failed as stale, as their own hint predicts for a PR that adds
modules; regenerated with `--write` and re-run green. Also run green earlier: `tests/test_fmp_*.py`,
`tests/test_synthetic_data_gate_*.py`, `tests/test_output_dir_test_isolation.py`,
`tests/test_atomic_write.py`, `tests/test_audit_synthetic_data_leftovers.py` (543 passed together
with the above before the regeneration). The full `make ci` / `make local-ci` was NOT run (out of
scope for this agent per the operator's instructions).

## Sample output (real OUTPUT_DIR, read-only, 2026-11-16 ~18:20 UTC)

`python -m observability.data_health`:

```
Data health: DEGRADED  (generated 2026-11-16T18:23:53.675065+00:00)
  Daemon: started pid=3061 started 2026-11-16T12:29:06.565699+00:00 interval 3600s
  Latest cycle: started 2026-11-16T17:29:08+00:00, 37 tickers, finished 2026-11-16T17:34:03+00:00
  Synthetic data: not_synthetic_per_log
  fmp: degraded
    plan_skip_call: 74x [news/stock]
    http_404: 1x [economics-calendar]
    stale_quote_rejected: 1x [ET]
    plan skips (persisted): unknown (fmp_plan_skips.json file not found (written by data/fmp_client.py when an endpoint is first latched; a daemon started on older code never writes it))
    plan skips (log since daemon start): income-statement-ttm, news/stock, batch-quote
  fred_macro: no_degradation_logged
    snapshot macro_kill_switch: False: MacroEconomicDTO.data_unavailable was not set for this snapshot's cycle (killSwitch is forced True when it is)
  edgar: no_degradation_logged
  gdelt: degraded
    cooldown: 81x
  yfinance_fallback: no_degradation_logged
  Dead letter: no_degradation_logged (0 entries: none; generated 2026-11-16T17:33:05.315115+00:00)
  execution_queue.json: age 50m (fresh), embedded ts 2026-11-16T17:34:02.329212+00:00
  state_snapshot.json: age 50m (fresh), embedded ts 2026-11-16T17:34:03.070602+00:00
  dead_letter.json: age 51m (fresh), embedded ts 2026-11-16T17:33:05.315115+00:00
```

`python -m observability.trade_postmortem --trade-id 18`:

```
#18   ASML   2026-10-09 -> 2026-11-03  P&L $-418.27 (-12.9%)  hold 25.0d  signal_risk_reduce  clump 15
  Entry 2026-10-09T15:55:11.876604+00:00 @ 1791.1550; exit 2026-11-03T15:05:32.759766+00:00 @ 1559.7800; qty 1.8007; commission $1.62
  Entry decision: STRONG BUY score 100, Kelly pre/post regime 0.0325/0.0324, macro RISK ON, HMM risk-on 0.997, decision price 1793.7293
    score components (non-zero): aroon_trend +15.0, cross_sectional_momentum +10.2, dividend_quality +10.0, edge_garch -20.0, forecast_alignment +10.0, graham_value -10.0, macd_momentum +10.0, macro_regime +10.0, multifactor -2.9, relative_strength +10.0, sortino_drawdown +10.0, timeseries_momentum +3.6
  Exit decision: RISK REDUCE score 32, macro NEUTRAL, HMM risk-on 0.002, fill vs decision -0.33%
  Regime at entry (snapshot): HMM state bull, risk-on n/a, market UNKNOWN (history/state_snapshot_20261009T150113Z.json, 0.9h before)
  Regime at exit (snapshot): HMM state sideways, risk-on n/a, market UNKNOWN (history/state_snapshot_20261103T140327Z.json, 1.0h before)
  MFE/MAE: MFE +0.0%, MAE 15.3% (daemon log post_trade_evaluation (...))
```

Aggregate (default run, 24 counted trades, SPY #2 excluded):

```
Aggregate (excluded trades left out): n=24, P&L $-2,693.24, win rate 38%
By close reason
  flatten                      n=1   P&L        $4.57  ...
  signal_risk_reduce           n=23  P&L   $-2,697.81  mean   $-117.30  win  35%  mean % -5.3%
By entry day (ET clump)
  2026-09-30                   n=4   P&L     $-210.19  win  25%
  2026-10-01                   n=1   P&L        $8.07  win 100%
  2026-10-09                   n=12  P&L   $-2,165.62  win  25%  mean % -8.1%
  2026-11-02                   n=7   P&L     $-325.50  win  57%  mean % -0.5%
By regime at entry (decision macro_status)
  RISK ON                      n=19  P&L   $-2,491.11
  unavailable                  n=5   P&L     $-202.13   (entries before paper_entry_snapshots)
By regime at entry (history snapshot HMM state)
  bear n=4 $-210.19 | bull n=12 $-1,613.71 | sideways n=8 $-869.34
```

This matches PR #1166's diagnosis: 80% of the realized loss comes from the 2026-10-09 batch, every
recorded entry was taken on a RISK ON / HMM risk-on >= 0.5 reading, and every exit is the single
`signal_risk_reduce` signal.

## Findings surfaced while building (not fixed here)

1. `market_regime` is `"UNKNOWN"` in 469 of 486 history snapshots and `hmm_risk_on_probability` is
   null in 476 of 486: `main_orchestrator.py`'s snapshot writer reads both from `macro_raw`, which
   usually does not carry those keys. The snapshot's `hmm_regime_state` is fine.
   The post-mortem therefore prefers the decision records for the probability.
2. `vix`/`yield_curve`/`sahm_rule`/`high_yield_oas` in the snapshot use `or 0.0` (a fabricated 0 when
   missing; CONSTRAINT #4 smell) in `main_orchestrator.py` — out of scope (do-not-edit file).
3. `FMPPaperBroker` rejected an `ET` close because the quote was 2,671,118 s (~31 days) old — a
   stale FMP quote for that symbol, now visible in the data-health report.
4. `shared/observability_telemetry.py::parse_log_lines` labels the log's local-time `asctime` as UTC;
   `data_health` re-reads it as local. The helper itself is unchanged.
5. `fmp_plan_skips.json` will only appear after the daemon restarts on this code and latches an
   endpoint; until then the report falls back to the latch's log lines (shown above).
6. `post_trade_evaluation` records are only logged for symbols still evaluated by the cycle, so some
   closed trades (e.g. TSM #26) have no MFE/MAE record yet; they show as unavailable.
7. The data-health report caught a real synthetic cycle: the 18:29 UTC cycle on 2026-11-16 had an empty
   price fetch and fell back to MockDataEngine (`Synthetic data: synthetic`; the writers correctly
   skipped the queue, snapshot, dead letter and paper orders).

## Audit follow-up (PR #1172 review, additive commit)

- **F1 — MFE/MAE join.** `evaluation_engine.py` now adds `"symbol"` to the `post_trade_evaluation`
  log payload (logging only; no metric changes; pinned by two new tests in
  `tests/test_evaluation_engine.py`). `pilots/calibration.py` passes `symbol=sym` so its records are
  labelled too; with no `intraday_provider` that kwarg changes nothing else (calibration only calls
  `calculate_edge_ratio`; it never parses the log payload). The join in `trade_postmortem.match_excursion` now requires
  `bridge_status == "bridged"` (the records measure the `TransactionsStore` trade the paper trade was
  bridged into), the same symbol, entry price and UTC calendar entry/exit dates (`_ledger_date`, the
  naive-UTC convention the log uses). Records without a symbol never match and are counted in the
  reason. Tests: a different symbol with equal price and dates is rejected; an unlabelled record is
  not matched; a non-bridged trade is unavailable.
  **ASML re-verification:** the earlier sample (MFE +0.0%, MAE 15.3%) was in fact ASML's own record —
  the price 1791.155 belongs only to `trades.trade_id 17` (ASML, 2026-10-09 15:55:11 -> 2026-11-03),
  and no other `trades` row has that price — but the old join could not prove it. Because every record
  in the retained logs predates the symbol field, MFE/MAE now print as unavailable ("10 older
  record(s) ... carry no symbol and are not matched") until the daemon restarts on this code.
- **F2 — lifetime coverage.** The "plan skips logged since daemon start" scan is `unknown` (with
  `covers_daemon_start: false` and a partial-coverage reason) when the oldest retained log line is
  after `daemon.started_at`; a latch found anyway is still `degraded`. When neither that scan nor
  `fmp_plan_skips.json` is readable, the FMP feed is `unknown`.
- **F3 — cycle age.** `latest_cycle.age_seconds`, `source_file`, `possibly_not_latest` and
  `possibly_not_latest_reasons` (older than 2x the daemon interval, found only in `investyo.log.1`, or
  `investyo.log` missing). A possibly-not-latest cycle makes the overall `unknown`.
- **F4 — per-pid latches.** `fmp_plan_skips.json` schema v2 keeps `{"latches": [...]}` per endpoint,
  one per pid (cap 20), so a script's latch never overwrites the daemon's; v1 entries are read and
  converted. Request/latch behaviour unchanged. Residual limit (documented): no cross-process file
  lock, so two simultaneous latches can lose one entry until that process latches again.
- **Swallowed errors surfaced.** `trade_postmortem.collect()` returns `notes`:
  `open_rows_unavailable` (clump counts are closed-only) and `entry_snapshots_unavailable` (trade ids
  and errors; those trades' entry decision says "read failed", not "not found"). The text output
  prints them.

## Integration items (not done here: files outside this agent's scope)

- **MCP wrappers** (`investyo_mcp_server.py`): two read-only tools, e.g.
  `get_trade_postmortem(trade_id=None, symbol=None, last=None, aggregate=False, strategy="main_pipeline")`
  -> `observability.trade_postmortem.collect(...)`, and `get_data_health()` ->
  `observability.data_health.build_report(output_dir=settings.OUTPUT_DIR, log_dir=settings.LOCAL_DATA_ROOT/"logs")`.
  Both return JSON-safe dicts already (`json.dumps(..., default=str)`).
- **Agent procedures** (`.claude/agents/*`):
  - `rh-risk-manager`: run `python -m observability.data_health --json` before the preflight; if
    `overall == "degraded"` with `synthetic.status == "synthetic"`, or `output_files["execution_queue.json"].stale`,
    say so and treat the queue as untrustworthy; cite FMP plan skips / FRED fallbacks in the veto text.
  - `rh-strategy-analyst`: run `python -m observability.trade_postmortem --symbol <SYM> --json` for each
    queued symbol with prior closed trades, and cite past entry/exit decision records and MFE/MAE.
  - `rh-reviewer`: include `python -m observability.trade_postmortem --aggregate --json` (P&L by close
    reason / entry day / regime) and the data-health `overall` in the daily summary.
- **`execution/agentic_preflight.py` / `agentic_cycle.py`**: optionally read `data_health.build_report()`
  and fail closed on a synthetic latest cycle or a stale queue (behaviour change: needs the operator's OK).
- **Index entries**: `docs/architecture/testing.md` (add `tests/test_trade_postmortem.py`,
  `tests/test_data_health.py`, and the `TestPlanSkipPersistence` class in `tests/test_fmp_client.py`);
  `CLAUDE.md`/`AGENTS.md` Commands block (two new read-only commands) if the operator wants them there.
