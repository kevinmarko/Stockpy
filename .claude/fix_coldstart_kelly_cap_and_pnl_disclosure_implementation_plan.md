# Fix: cold-start KELLY_CAP, P&L entry-cost disclosure, Edge Ratio split guard, queue pacing

Branch `fix-coldstart-kelly-cap-and-pnl-disclosure`. Area 3 of the 2026-11-23 analyst review
(paper-pipeline sizing and P&L honesty). Bug fixes, allowed under the feature freeze.

## Verified findings (2026-11-23)

1. **Cold-start sizing ignores `KELLY_CAP`.** `sizing/kelly.py::kelly_sizing_for_strategy._vol_fallback`
   and `strategy_engine.py::_raw_kelly_or_vol_target_sizing` return
   `VOL_TARGET/vol x scale_in`, bounded only by `MAX_LEVERAGE` (2.0) and then
   `MAX_POSITION_WEIGHT` (1.0 in the live `.env`). The Kelly paths are capped at `KELLY_CAP`
   (0.20); the fallback is not, so a 2%-vol name at n=26 sizes at 1.0 and the daily entry cap
   (ranked by Kelly) prefers the lowest-vol names.
2. **Freeze P&L omits entry costs.** `paper_closed_trades` stores only the exit `commission`;
   entry fees are prorated into `realized_pnl` only for positions opened after #1194
   (merged 2026-11-18T20:05:39Z). All 26 counted closes and all 5 open positions predate it
   (`paper_positions.entry_fees` = 0.0). No source exists to backfill them.
3. **Edge Ratio uses raw fills against adjusted bars.** `evaluation_engine._symbol_scoring_edge_ratio`
   (and the display path in `evaluate_portfolio`, and `calculate_edge_ratio`) compare the raw
   `entry_price` with split/dividend-adjusted High/Low. A 4:1 split after entry turns into a
   ~75% MAE.
4. **Queue pacing outruns the rate cap.** `main_orchestrator._execute_broker_orders` drains the
   priority queue at `EXECUTION_QUEUE_LEAK_RATE_PER_SEC` (2.0/s, queue enabled in the live `.env`),
   but `PreTradeRiskGate.max_order_rate_check` refuses beyond `MAX_ORDER_RATE_PER_MIN` (10) in a
   wall-clock 60 s window, so the 11th+ order in a cycle is dropped.

## Changes

1. New `sizing/vol_target.py::cold_start_vol_target_weight(realized_vol, n_trades, min_trades,
   target_vol, max_leverage, kelly_cap)` — one implementation both fallbacks call:
   non-finite/non-positive vol -> `(0.0, "cold_start_no_vol")` as before; weight =
   `min(volatility_target_weight, kelly_cap) x scale_in` (cap first, then ramp — changed after
   review so the ramp still scales capped names in; non-finite cap -> fail closed to 0.0). Tag
   `vol_target_fallback(scalein=..,n=..)`, plus `,kelly_cap` when the cap bound.
   `sizing/position_sizer.py::detect_raw_cap_binding` reports `cold_start_kelly_cap` for that tag,
   which `size_position` does not count as `was_capped` (it would trip the live-on cap escalation
   and alert every cycle). Advisory's own path never emits the tag, so its telemetry is unchanged.
   `size_position` stays the single composition point.
2. `scripts/feature_freeze_status.py`: `ENTRY_FEES_RECORDED_SINCE` constant (the #1194 merge time);
   `summarize` adds `entry_costs_unrecorded` (counted closes whose entry predates it or is unknown),
   `pnl_basis` text; `collect_status` adds `entry_costs_unrecorded_open` (open pipeline positions
   with 0/NULL `entry_fees` or pre-cutoff entry; None when unreadable). Text output says the P&L is
   gross of entry costs for those trades. No estimate is merged into realized P&L.
3. `EvaluationEngine._entry_consistent_with_bar(entry_price, bar_low, bar_high)` (2% tolerance):
   the scoring path skips a trade whose fill is outside the first hold bar's range and reports
   skip counts (optional `skipped` out-dict + log); `evaluate_portfolio` and
   `calculate_edge_ratio` leave MFE/MAE/Edge NaN for such a trade.
4. `execution/priority_queue.py::effective_leak_rate(leak_rate, max_order_rate_per_min)` =
   `min(leak, 0.9 x rate/60)` when both are positive; `main_orchestrator` uses it. Gate untouched.

## Tests

- `tests/test_kelly_cold_start_kelly_cap.py`: vol 0.02, n=26 -> weight <= KELLY_CAP on both paths;
  normal case (vol 0.6) unchanged; NaN vol -> 0.0; detect_raw_cap_binding tag.
- `tests/test_feature_freeze_status.py`: pre-migration position/close flagged; post-migration not.
- `tests/test_edge_ratio_scoring_inputs.py`: synthetic 4:1 split after entry -> ratio unchanged
  (trade skipped) or NaN, skip count reported.
- `tests/test_priority_queue_rate_pacing.py`: 12 sells with a fake clock against the real
  `max_order_rate_check` all pass.

## Docs

- `docs/known_issues/paper_pipeline_losses_regime_flip_entries_2026_11.md`: live flag values
  (runtime-flags store) and the KELLY_CAP fix.
- `docs/architecture/signal-engines.md` sizing notes.
- `.claude/fix_coldstart_kelly_cap_and_pnl_disclosure_{task,walkthrough}.md`.

## Paper behaviour that changes (PR text)

- Cold-start buy weights are capped at `KELLY_CAP` (0.20) instead of up to `MAX_POSITION_WEIGHT`.
- Priority-queue drain paced at <= 0.15 orders/s (10/min x 0.9) instead of 2/s.
- Scoring Edge Ratio skips trades whose fill is inconsistent with the adjusted entry bar.
