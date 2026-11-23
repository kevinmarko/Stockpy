# Walkthrough: cold-start KELLY_CAP, P&L entry-cost disclosure, Edge Ratio split guard, queue pacing

## 1. Cold-start sizing ignored KELLY_CAP
Below 30 closed trades both fallbacks (`sizing/kelly.py::kelly_sizing_for_strategy._vol_fallback`
and `StrategyEngine._raw_kelly_or_vol_target_sizing`) returned `VOL_TARGET/vol x n/30`, bounded only
by `MAX_LEVERAGE` (2.0) and `MAX_POSITION_WEIGHT` (1.0 live). CRAC (vol 0.02) sized at 1.0, and the
daily entry cap (ranked by Kelly Target) picked the lowest-vol names first.

Now both call `sizing/vol_target.py::cold_start_vol_target_weight`:
`min(volatility_target_weight(vol), KELLY_CAP) x min(1, n/min_trades)`. Missing/non-finite/non-positive
vol -> `(0.0, "cold_start_no_vol")`; unusable cap -> 0.0 (fail closed). The tag gains `,kelly_cap` when
the cap bound. Cap-then-ramp (a reviewer's catch) keeps the WS3 ramp meaningful: 0.173 at n=26
instead of a flat 0.20 from n≈3.

`detect_raw_cap_binding` maps that tag to `cold_start_kelly_cap`. `size_position` reports it as the
binding constraint but not as `was_capped`: the live runtime-flags store has
`SIZING_CAP_ESCALATION_ENABLED` and `SIZING_CAP_ALERT_ENABLED` on, and a near-universal cap counted as
a cap event would halve weights after 5 cycles and alert every cycle (found by `/code-review high`).
Advisory's own vol-target path emits no suffix, so its telemetry is unchanged.

## 2. Freeze P&L gross of entry costs
`paper_closed_trades` keeps only the exit commission; entry fees are prorated into `realized_pnl`
only for positions opened after #1194 (2026-11-18T20:05:39Z). Live DB: all 26 counted closes and all
5 open positions predate it (`entry_fees` 0.0). `feature_freeze_status.py` now adds
`entry_costs_unrecorded`, `entry_costs_unrecorded_open` (None when unreadable) and `pnl_basis` to
`--json`, and prints the disclosure. Nothing is estimated into the total.

## 3. Edge Ratio on raw fills vs adjusted bars
`EvaluationEngine._entry_consistent_with_bar` (first hold bar, ±2%). The scoring path skips such
trades (optional `skipped=` out-dict + an INFO log); `calculate_edge_ratio` and `evaluate_portfolio`
leave MFE/MAE NaN. A whole-hold-range variant was tried and rejected: a split *during* the hold puts
the raw fill inside the post-split part of the range (the split regression test caught it). Test
fixtures were changed to fill inside their entry bars (the old ones did not).

## 4. Queue pacing vs the order-rate cap
`execution/priority_queue.py::effective_leak_rate` = `min(leak, 0.9 x MAX_ORDER_RATE_PER_MIN/60)`;
`main_orchestrator._execute_broker_orders` uses it (gate untouched; it reads wall-clock time, so pacing
works). Logs the expected drain time. The queue takes an injectable clock/sleep for tests.
Not covered: the inline path when the queue is disabled (the default; the live `.env` enables it).

## Verification
Targeted suites listed in the PR; `make local-ci` table in the PR.
