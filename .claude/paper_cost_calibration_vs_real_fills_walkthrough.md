# Paper cost calibration vs real fills — walkthrough

Branch `paper-cost-calibration-vs-real-fills`. Plan:
`.claude/paper_cost_calibration_vs_real_fills_implementation_plan.md`.

## What was built

A read-only report that answers one question: **is paper optimistic or pessimistic about trading
costs?** For each real Robinhood fill it finds a reference price at the fill time, measures the
realized slippage, and sets it next to what `TieredCostModel` would have charged for the same order.

| File | Role |
|---|---|
| `validation/paper_cost_calibration.py` | Pure core: reference resolution, per-fill measurement, bootstrap, bucket verdicts, markdown. No I/O, no store import. |
| `scripts/paper_cost_calibration.py` | CLI. Fills from `BrokerFillsStore(readonly=True)` or `--fills-json`; bars from `--fetch` (FMP) or `--bars-dir`; optional `--quotes-csv`, `--market-caps`; markdown to stdout or `--out`. |
| `tests/test_paper_cost_calibration.py` | 31 tests: synthetic day with planted slippage per tier, every unmeasured path, no-peek, sign convention, model parity, CLI end-to-end, store never written. |
| `docs/architecture/execution.md`, `docs/HOW_TO_GUIDE.md` | Definitions; operator how-to. |
| `docs/settings_field_census.{md,json}` | Regenerated (file count 461 → 463 only). |

## Decisions and why

1. **The compared figure is the model's *implicit* cost (half-spread + slippage), not its total.**
   The paper broker fills at FMP's last trade and deducts the whole charge as cash. A real fill's
   price deviation from the quote can only reflect spread and impact. Robinhood charges SEC/TAF
   outside the fill price. Putting fees in the gap would make the model look too expensive.
   Fees are still shown per fill.
2. **Reference = the close of the last bar that ENDED at or before the fill.** The bar that
   contains the fill could include the fill's own print, which would bias realized slippage
   toward 0. That bar is never read (`test_no_peek_future_bars_never_change_the_reference`).
   The trade-off is that the reference is up to one bar old, so 1-minute bars are the default and
   references older than 300 s are rejected.
3. **Extended sessions are not compared without a quote.** Paper fills them at the real ask/bid
   (`spread_paid=True`, modelled spread 0). The honest model figure is that quote's half-spread.
   No bid/ask history is archived, so these fills show realized only, with the verdict "no model
   figure". Showing 0 would fabricate a comparison.
4. **Session = `paper_session` with the offline clock.** This labels a fill exactly as the paper
   ledger would label an order at that instant (holidays, half days), without touching the network.
5. **Local iid bootstrap.** `lab_stats` is moving-block for daily series and `cluster_bootstrap`
   is clustered. Per-fill slippage is close to independent, so the simple version is the right
   tool. It is seeded, so a report reproduces exactly.
6. **The > 500 bps guard** excludes splits and bad bars as unmeasured, with the reason shown.
   Excluding them is not fabricating anything, and every excluded fill is listed.

## Read-only proof

- The CLI opens the store with `readonly=True` (a database-level read-only engine).
  `test_reads_store_read_only_and_never_writes` spies the constructor, patches every write
  method to raise, and checks the SQLite file's SHA-256 is unchanged.
- `test_cli_imports_no_writer` checks that neither module mentions `record_fills(`,
  `apply_fill(`, `transactions_store` or `paper_account_store`.
- Nothing under `sizing/` or `execution/` imports either module, and the existing isolation guard
  in `tests/test_broker_fills_store.py` passes.
- The one side effect outside `--out`: with `--fetch`, `data/fmp_client.py` may note an
  out-of-plan endpoint in `fmp_plan_skips.json`. Every FMP caller does that; it is an
  observability file, not a store.

## Verification

- `pytest tests/test_paper_cost_calibration.py tests/test_broker_fills_store.py`: 53 passed.
- Guards: `test_scripts_bootstrap`, `test_no_missing_call_timeouts`,
  `test_measure_settings_census` (after regenerating), `test_offline_network_guard_pinned`,
  `test_claude_artifact_naming`, `test_help_content`: all pass.
- `scripts/local_ci.py --profile quick`: see the PR body.

## Open items / next steps

- Run on the Mac (command in the PR and in HOW_TO_GUIDE §11). If FMP refuses `1min`, try `5min`.
- If a tier or size bucket says "model too cheap" with n ≥ 10, retune
  `TieredCostModel.spread_bps_by_liquidity` / `slippage_bps_market_order` in a **separate** PR.
  That changes paper behaviour and needs its own plan.
- FMP intraday timestamp convention (ET, labelled by start) is assumed and was never live-probed.
  Check one fill by hand on the first Mac run. `--bar-label end` flips the assumption.

## Update 2026-11-26: extended-hours fills are now measurable

The first Mac run listed fills made pre-market / after-hours as **unmeasured**: `--fetch` asked FMP's
`/historical-chart` for intraday bars without `extended=true`, so the response held only 09:30-16:00
ET and no bar ended before such a fill. `--fetch` now requests `extended=true` for every symbol-day
with a fill outside the regular session; those fills get a bar reference and a realized figure (still
"no model figure" without a quote, decision 3). A day FMP has no extended bars for stays unmeasured
with its reason. Detail: `.claude/paper_cost_calibration_extended_hours_walkthrough.md`.
