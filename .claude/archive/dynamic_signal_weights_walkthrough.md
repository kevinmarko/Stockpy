# Dynamic signal weights — walkthrough (Workstream A: engine and wiring)

Plan: `.claude/dynamic_signal_weights_implementation_plan.md`. Task list:
`.claude/dynamic_signal_weights_task.md`.

## What changed

The entry score's static weights can now be scaled per module by evidence the platform already
has, and the scaling is recorded every cycle. The default mode is `shadow`: computed, recorded and
explained, **not applied**. No score changes until the operator sets
`DYNAMIC_SIGNAL_WEIGHTS_MODE=on`.

**Default-value note.** The operator said on 2026-11-21 that features ship on. CLAUDE.md's
default-value policy keeps trading-behavior changes off/opt-in. `shadow` is the explicit exception:
the feature runs every cycle (state file, panel, snapshot block), but the scores are byte-identical
to `off` until the flip.

## Files

| File | Change |
|------|--------|
| `signals/dynamic_weights.py` (new) | `module_ic_stats`, `newey_west_t`, `gate_evidence`, `compute_weight_multipliers`, EMA state, `refresh_daily_decision`, `resolve_effective_weights`, `entry_context_fields` |
| `data/signal_score_panel_store.py` (new) | `signal_module_scores_daily` raw score panel |
| `scripts/backfill_signal_score_panel.py` (new) | One-time backfill from `OUTPUT_DIR/history` snapshots (dry run by default) |
| `signals/aggregator.py` | `weights=None` → resolver; `last_effective_weights` |
| `strategy_engine.py` | `evaluate_security(..., signal_weights=)`; Score_Components from the applied weights |
| `pipeline/production_steps.py` | `StrategyEvalStep`: decision before scoring, publish weights/decision, panel write; attrs lifted by `RunPipelineStep`; snapshot kwargs |
| `main_orchestrator.py` | snapshot `signal_weights_used`, `dynamic_signal_weights` |
| `pilots/scoring.py` | `_snapshot_signal_weights`: back-out divides by the recorded weights when present |
| `execution/trade_context.py` | entry `signal_weights_mode`, `signal_weight_multipliers_applied` |
| `scripts/preflight_check.py` | `check_dynamic_signal_weights` (WARN only when `on` and stale/unavailable) |
| `settings.py`, `settings_keysets.py`, `shared/env_io.py`, `.env.example` | four settings; MODE in DANGEROUS_KEYS; ALLOWED_KEYS |
| `conftest.py` | panel-store isolation (per test + session baseline) |
| `tests/test_state_snapshot_parity.py` | both new top-level keys pinned orchestrator-only |
| `docs/settings_field_census.{json,md}`, `docs/settings_liveness.json` | regenerated with `--write` |

## Public signatures (Workstream C imports these)

```python
module_ic_stats(panel, closes, horizon=10, window=120, *, as_of=None,
                min_cross_section=15, modules=None) -> Dict[str, Dict[str, Any]]
compute_weight_multipliers(evidence, base_weights, *, disabled=(), min_multiplier=0.25,
                           max_multiplier=1.25) -> Dict[str, Dict[str, Any]]
resolve_effective_weights(market_regime, *, base_weights=None, regime_weights=None,
                          mode=None, state=None, today=None) -> Tuple[Dict[str, float], Dict[str, Any]]
```

`panel` is long `[trading_date, symbol, module, raw_score]`; `closes` is wide (dates × symbols).
`evidence[module] = {"gate": {"verdict", "proxy", ...}, "ic": module_ic_stats(...)[module]}`.

## Decisions and deviations from the plan text

- **Resolution happens at `aggregate()` time**, not in `__init__`: the regime comes from the
  call's `SignalContext`. `__init__(weights=None)` marks the aggregator as resolver-driven.
- **Proxy flag** = a module validated only inside one small blend Pilot (2–4 modules with a
  validation id). Today that is `macd_momentum` and `aroon_trend`, via `macd_trend` (failed, so 0.625).
- **Panel day rule:** the first cycle of each ET trading day wins. The score is computed before that
  session's close, and the forward return is measured from it, so there is no lookahead. Closes for
  the live IC are cut to the last completed session.
- **The MIN_MULTIPLIER floor never binds** with the plan's formulas: both factors bottom out at 0.5.
  It is kept as a defensive bound. Pinned by a test.
- **The plan's Verification line "in on mode Σ|weights| is preserved"** contradicts §2's "No
  rescaling" (which the review settled). This implements §2: total weight is not preserved, and
  Score_Components sums to the score.
- **Status:** `ok` (every non-pinned module has a known gate verdict), `partial` (some gate verdict
  `unknown`), `stale`, `unavailable`.
- `api/metrics_api.py` and the MCP server need no change: they build `SignalAggregator(global_registry)`,
  which now goes through the resolver.

## Verification (this session)

Targeted suites, run with `-n 3`, all green:
- New: `tests/test_dynamic_signal_weights_{ic,multipliers,state,wiring}.py`.
- Requested set: `test_aggregator_nan_guard`, `test_strategy_engine`, `test_state_snapshot_parity`,
  `test_pilots_scoring`, `test_paper_trade_entry_exit_context`, `test_preflight`,
  `test_settings_liveness`, `test_measure_settings_census`, `test_live_weight_deployability_check`,
  `test_gui_env_io*`, `test_settings_keysets`. 697 passed.
- Every other test file that touches `SignalAggregator`, `StrategyEvalStep`, `evaluate_security`,
  `build_entry_context`, `_write_state_snapshot`, `pilot_holdings` or `resolve_regime_weights` (62
  files), plus `test_no_missing_call_timeouts`, `test_no_iterrows_in_core_engines` and
  `test_runtime_flags`, with `-m "not network and not slow"`. 2526 passed.
- `make ci` / `make local-ci` were NOT run here. The lead runs them serially.

## Live shadow decision (read-only, 2026-11-21)

Computed with the in-memory backfill (42 trading days, 186 symbols, from `OUTPUT_DIR/history`),
stored closes (`HistoricalStore(readonly=True)`) and the live `validation_runs` verdicts. Nothing
was written. Every module's IC is `immature` (n_eff ≤ 3.4) or `undefined`, so the decision is the
gate prior alone:

| Module | Base | Raw mult | Raw proposed | Gate |
|---|---|---|---|---|
| cross_sectional_momentum, rsi_extremes, graham_value, forecast_alignment, lgbm_ranker | 15/20/15/10/0.1 | 0.5 | half | failed |
| macd_momentum, aroon_trend | 15/15 | 0.625 | 9.375 | failed via `macd_trend` (proxy) |
| news_catalyst | 10 | 0.75 | 7.5 | never validated |
| macro_regime | 45 | 1.0 | 45 | pinned |
| dividend_quality, relative_strength, sortino_drawdown, edge_garch, timeseries_momentum, rsi2_mean_reversion, multifactor, sector_quality_rank | — | 1.0 | unchanged | deployable |

Total weight would go from 280.1 to 236.3 at the raw multipliers. Since the review fixes, the smoothed
vector starts from 1.0 and moves 30% of the way toward the raw value each trading day, so the first
applied day would be 0.85 / 0.8875 / 0.925 for the 0.5 / 0.625 / 0.75 rows. The live panel starts empty: the
daemon fills it from its first trading-day cycle after a restart on this code. Running
`scripts/backfill_signal_score_panel.py --write` (the operator's call) adds the ~42 historical days.

## Review fixes (independent review of PR #1261)

1. **IC could almost never mature.** The window now counts the last `window` matured days with a
   DEFINED IC (`ic.dropna().iloc[-window:]`); `DYNAMIC_SIGNAL_WEIGHTS_IC_WINDOW_DAYS` default 60 → 120
   (n_eff up to 12); preflight WARNs when window / horizon < 6 (any mode but off).
2. **Lost gate evidence relaxed failed verdicts.** `gate_evidence(strict=True)` (the daily refresh)
   raises when `validation_runs` returned nothing and no mapped strategy has a readable report → the
   stale-hold path. An `unknown` verdict never lifts a module above its previous smoothed multiplier.
3. **Degraded first cycle locked in as ok.** With panel rows present, closes with < 15 symbols or a last
   bar older than the previous trading day raise → stale-hold.
4. **Circular byte-identity test.** Replaced by a hand-computed baseline (`50 + Σ score ×
   resolve_regime_weights(...)[name]`, clipped, plus the Action Signal ladder), on both the per-ticker
   path and the precomputed-tuple + `signal_weights=` path, with a non-empty `REGIME_SIGNAL_WEIGHTS`
   override and a disabled module.
5. **Pre-close bar cut untested.** End-to-end test through `refresh_daily_decision`: 15:00 ET ignores
   today's bar, 16:30 ET uses it, and perturbing today's bar pre-close leaves the block bit-identical.
6. **`applied: true` from an unpersisted state.** `applied` / `applied_weight` now come from the state
   file the resolver reads (`load_state(path)` after the write), not the in-memory new state.

Nits: `sqlalchemy.inspect(engine).has_table` for the missing panel table; closes rows with < 15 real
closes dropped before the row-based horizon; first-ever EMA prior 1.0; a reseeded state is due the same
day; fsync before `os.replace`; the outer failure block reports the real mode; MIN_MULTIPLIER
description says 0.5 is the lowest reachable; plan Verification line corrected (total weight is not
preserved).

**Runtime-flags typed confirmation (checked, no gap in this PR).** `runtime_flags_writer.write_override`
itself has no confirmation by design (its docstring: a UI concern). The API paths that call it do:
`api/pilots_api.py::_validate_and_write_payload` (the settings editors) pops any `DANGEROUS_KEYS`
member without an exact `confirm` echo BEFORE `env_io.write_many_atomic` and `_apply_live_overrides`,
and `_require_dangerous_confirmation` gates the execution-mode endpoint. `DYNAMIC_SIGNAL_WEIGHTS_MODE`
is in `DANGEROUS_KEYS`, so it inherits that gate; it is not yet in the settings editor's tunable index
(Workstream B owns `api/pilots_api.py`), so today an API write is refused as `unknown_key`. The CLI
writer and a direct `.env` edit are operator actions with no confirmation, as for every other
dangerous key.
