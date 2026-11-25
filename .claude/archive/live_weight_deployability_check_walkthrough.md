# Live-weight deployability check: walkthrough

What changed: `shared/live_weight_deployability.py` (new), `check_live_weight_deployability` in `scripts/preflight_check.py`, a `live_weight_deployability` key in `state_snapshot.json`, tests, docs.

Read-only run against the live `reports/` (2026-11-21): 17 live-weighted modules, 8 flagged.
- failed: rsi_extremes (20; DSR 0.929, Sharpe 0.42), cross_sectional_momentum (15; PBO 0.867), graham_value (15; Sharpe 0.49), forecast_alignment (10; DSR 0.598, Sharpe 0.11), lgbm_ranker (0.1; DSR 0.648, Sharpe 0.16).
- never_validated: macd_momentum (15) and aroon_trend (15), validated only inside the `macd-trend` blend Pilot; news_catalyst (10), no backtest.
- deployable: macro_regime, edge_garch, dividend_quality, multifactor, sector_quality_rank, timeseries_momentum, relative_strength, rsi2_mean_reversion, sortino_drawdown.
Live .env weights equal the defaults; DISABLED_SIGNAL_MODULES holds only the two retired options modules.

Caveats: several mapped strategies are narrower proxies of the live module (see `pilots/catalog.py`); a reports/ directory absent (e.g. a fresh worktree) makes every mapped verdict `unknown`.

Verification: `pytest tests/test_live_weight_deployability_check.py tests/test_state_snapshot_parity.py tests/test_preflight.py tests/test_pilots_strategy_matrix.py tests/test_no_missing_call_timeouts.py` green.
