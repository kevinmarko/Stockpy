# Agent tools: trade post-mortem + data-health report — Implementation Plan

Branch: `agent-tools-postmortem-and-data-health`. Operator-approved (chat) as measurement and
observability of existing behavior, which the step 7 feature freeze allows. Nothing here changes
what the pipeline trades, sizes or gates.

## Goal

Two read-only diagnostics the `rh-*` agents and the operator can run through Bash:

1. `python -m observability.trade_postmortem [--trade-id N | --symbol X | --last N] [--aggregate] [--strategy main_pipeline|all] [--json]`
2. `python -m observability.data_health [--json]`

## What is actually persisted (found, not assumed)

| Need | Persisted where | Notes |
|---|---|---|
| Entry/exit dates, prices, P&L, hold, close reason | `paper_closed_trades` via `PaperAccountStore(readonly=True).get_full_closed_trades()` | readonly engine through `db_config.create_readonly_db_engine` |
| Decision-time entry record | `paper_entry_snapshots` (`get_entry_snapshot(entry_snapshot_id)`), `key_indicators_json` built by `execution/trade_context.py::build_entry_context` (score, action, Kelly pre/post regime, HMM risk-on prob, macro status, `score_components`, advisory rationale) | rows before 2026-10-09 have no snapshot -> "unavailable" |
| Decision-time exit record | `paper_closed_trades.exit_context_json` (`build_exit_context`) | `price_at_decision` lets us report fill-vs-decision |
| Regime at entry / exit | (a) the decision records above (`macro_status`, `hmm_risk_on_probability`, `hmm_regime_state`); (b) `OUTPUT_DIR/history/state_snapshot_<UTC>.json` (`hmm_regime_state`, `hmm_risk_on_probability`, `market_regime`) — latest snapshot at or before the event, never after, with its age reported; older than 72 h -> unavailable | |
| MFE / MAE | NOT in any table. `EvaluationEngine.calculate_edge_ratio` logs `{"metric": "post_trade_evaluation", trade_entry_price, entry_date, exit_date, mfe, mae, ...}` to the daemon log every cycle for each closed `TransactionsStore` trade (bridged paper trades). No symbol in the record, so the join is (entry price within 1e-6 relative, entry date, exit date); 0 matches -> unavailable, >1 distinct payloads -> ambiguous/unavailable. Only as far back as the rotated logs go. | |
| `queue_sources/*.json`, `execution_queue.json` | current cycle only (overwritten) | not a historical record; not used for past trades |
| FMP 402/403 plan skips | in-process `_fmp_dead_endpoints` only | **new**: `data/fmp_client.py` persists `OUTPUT_DIR/fmp_plan_skips.json` |
| FRED/macro unavailability | not persisted; log lines (`Error fetching economic data from FRED`, `Failed to calculate Sahm Rule from FRED`, `fetch_macro_raw is returning fabricated`, `FRED API not initialized`) + `state_snapshot.json.macro_kill_switch` (`killSwitch` is forced True when `data_unavailable`, so False proves it was not set) | |
| EDGAR / GDELT cooldowns, yfinance fallbacks | in-process only; log lines | log parser |
| Dead-lettered symbols | `OUTPUT_DIR/dead_letter.json` | |
| Synthetic cycle | not persisted except the CRITICAL `SYNTHETIC DATA:` log line and the run's progress message | log parser |

## Design

### `data/fmp_client.py` (the only shared module edited)
- `_mark_endpoint_dead` (fires once per endpoint per process) calls new `_persist_plan_skip(path, reason)`:
  read-merge-write `OUTPUT_DIR/fmp_plan_skips.json` (`schema_version`, `updated_at`,
  `endpoints: {path: {reason, first_latched_at, last_latched_at, pid}}`), temp file + `os.replace`,
  guarded by a module lock, never raises (CONSTRAINT #6; a failed write is a DEBUG log).
- Path resolves `settings.OUTPUT_DIR` lazily (tests: conftest redirects `OUTPUT_DIR`; plus a
  `_fmp_plan_skips_path_override` hook like `_fmp_throttle_state_path_override`).
- Synthetic-data gate: the record describes real HTTP answers from FMP, independent of the
  cycle's market data, i.e. the "real vendor data" class the gate deliberately keeps
  (`pipeline/synthetic_gate.py` docstring). `fmp_client` has no `ctx`; documented in code.
- No behaviour change to requests, latching, breaker or return values.

### `observability/trade_postmortem.py`
- Reuses `scripts/feature_freeze_status.py` helpers: `PIPELINE_STRATEGY_ID`, `EXCLUDED_TRADES`
  via `_exclusion_reason`, `_parse_ts`, `_hold_days`, `_finite`, `_ET`, `_UNAVAILABLE`.
- Per trade: identity, entry/exit ts + prices, qty, side, realized P&L/%/commission, hold days,
  close reason, excluded + reason, entry-day clump (date in ET + number of pipeline entries that
  day), entry decision record, exit decision record (+ exit fill vs decision price), regime at
  entry/exit (decision record + history snapshot), MFE/MAE (log join) — every missing piece is
  `{"status": "unavailable", "reason": ...}`.
- Aggregate: P&L by close reason, by entry day (clump), by regime at entry (decision
  `macro_status`, and history-snapshot `hmm_regime_state`), each with n, n with P&L, total, mean,
  win rate, mean pnl % — None when empty. Excluded trades are listed, never aggregated.
- Pure functions take plain dicts so tests need no DB; `collect()` does the I/O.

### `observability/data_health.py`
- Log parser: reuses `shared/observability_telemetry.py::parse_log_lines` (formatter regex),
  re-interprets its timestamps as machine-local time (the file handler writes `asctime` in local
  time; that helper labels them UTC — noted, not changed here).
- Latest cycle window: last `Initiating concurrent data fetching for N tickers` line to the
  following `Master Orchestration finished successfully.` (finished) or end of file (unfinished/
  in-progress). Searches `investyo.log` then `investyo.log.1`.
- Rule table (documented, tested) mapping message patterns -> feed + event kind: FMP plan skips,
  cooldown, 429/5xx, 404, stale-quote rejections; FRED fallbacks; EDGAR cooldown/429; GDELT
  cooldown/429; yfinance fallbacks; synthetic marker.
- Status vocabulary per item: `degraded`, `no_degradation_logged` (window parsed, nothing
  matched), `unknown` (no log / no window / no file). Overall is `degraded` > `unknown` >
  `no_degradation_detected`. Never "healthy".
- FMP plan skips: persisted record joined to `daemon.json` pid + `started_at` (current daemon
  process) and, separately, log ERROR lines since daemon start.
- Dead letter + output-file staleness (`execution_queue.json`, `state_snapshot.json`,
  `dead_letter.json`): mtime/age, embedded timestamp, compared with the daemon interval
  (`daemon.json.interval_seconds`); interval 0/missing -> staleness "unknown". Outside the
  04:00–20:00 ET weekday window (`shared.market_hours.is_extended_hours`) staleness is reported
  with `inside_run_window: false`.

## Tests (fixture data, no network, no real DB)
- `tests/test_trade_postmortem.py`: tmp sqlite via `PaperAccountStore(db_url=...)`, fixture
  history snapshots and a fixture log; honesty cases (empty ledger, missing snapshot dir, no
  entry snapshot, ambiguous MFE match, excluded trade labelled and not aggregated, snapshot after
  the event never used).
- `tests/test_data_health.py`: fixture `OUTPUT_DIR` + log; honesty cases (missing log, missing
  files, unfinished cycle, synthetic cycle, pid mismatch in plan-skip record).
- `tests/test_fmp_client.py`: plan-skip persistence on 402/403/entitlement body, merge across
  endpoints, failure to write never raises, non-plan 402 not persisted.

## Documentation step
- `docs/architecture/observability-and-apis.md`: new section for both tools + the
  `fmp_plan_skips.json` file.
- `docs/RUNBOOK.md` §3.16 (feature freeze/trade quality): pointer to the post-mortem tool; the
  FMP troubleshooting section: pointer to the data-health report.
- `docs/FMP_INTEGRATION.md`: one line about the persisted plan-skip record.
- Not edited (out of scope per operator): `CLAUDE.md`/`AGENTS.md`, `docs/architecture/testing.md`,
  `investyo_mcp_server.py`, `.claude/agents/*` — integration items listed in the walkthrough.

## Verification
`/Users/kevinlee/Stockpy-live/.venv/bin/python -m pytest tests/test_trade_postmortem.py
tests/test_data_health.py tests/test_fmp_client*.py tests/test_no_missing_call_timeouts.py
tests/test_feature_freeze_status.py -q`, `ruff check . --select=F821,F822,F823,E9`, then each
CLI once read-only against the real `OUTPUT_DIR`.
