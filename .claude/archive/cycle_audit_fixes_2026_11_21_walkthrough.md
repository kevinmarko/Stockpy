# Cycle-audit fixes (2026-11-21) — walkthrough

## What was wrong and how it was found
1. **Meta-labeler.** `bootstrap_meta_registry` warned every cycle that the loaded object was a
   RandomForest. The operator's `~/.stockpy_local/ml_models` holds dated MetaLabeler pickles
   (`meta_timeseries_momentum_20261101.pkl`) next to old per-horizon diagnostics from the previous
   `ml/forecast_backfill.py` naming (`meta_timeseries_momentum_90d.pkl`, `_180d`, …). `sorted(glob)`
   puts `_90d` after `_20261101`, so the wrong file loaded. The current backfill writer already uses
   `backfill_diag_*`; the old files are leftovers.
2. **Timer.** `_timer_loop` waited `interval` seconds from thread start. On 11-20 restarts at 09:23,
   09:57, 10:58 and 12:10 ET kept resetting it, so no interval cycle finished all morning.

## What changed
- `ml/models/base.py::latest_dated_pickle` + its two callers (meta-labeler, LGBM ranker).
- `desktop/daemon_runtime.py::_anchored_first_interval_wait`, `_timer_loop`'s `anchor_pending`,
  `reporting/progress.py::read_last_cycle_started_at`.

## Live behaviour after the merge and a daemon restart
- Meta-labelers load the 11-01 models, which are not deployable, so nothing registers: no trading change.
- The first cycle after a restart runs when the last cycle's start + interval is reached (at least 60 s
  after start), not a full interval after the restart.

## Not changed, and why
- **HMM risk-off 1.000:** the market really is in the model's stress state (VIX 28.4). The value is
  overconfident in magnitude, not wrong in direction. Any T/k change should first be measured with
  `validation/pit_hmm_regime.py::build_pit_hmm_series`.
- **FMP ET:** FMP has no ET bars after 11-11; the yfinance substitution handles it honestly.

## Residual risks
- A runtime-flags write that re-applies `ORCHESTRATOR_INTERVAL_SECONDS` still resets a steady-state
  wait (the live store doesn't contain that key today).
- `progress.json` is machine-wide, so a standalone or `make verify` run also anchors the daemon.
