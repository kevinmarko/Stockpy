# Paper cost calibration vs real Robinhood fills — implementation plan

Branch: `paper-cost-calibration-vs-real-fills` (from `origin/main` 13d461e).
Approved by the operator's coordinating session as a brief (no plan mode).

## §0 Dependency check (live code, read 2026-11-25)

| Need | Existing canonical code | Use |
|---|---|---|
| Real fills | `data/broker_fills_store.py::BrokerFillsStore(readonly=True).all_fills()` → `data.robinhood_orders.OrderFill` (symbol, side, quantity, average price, `last_transaction_at` UTC, order_id). No order type, no fees, no bid/ask. | Read-only engine; never `record_*`. |
| Paper cost model | `execution/cost_model.py::TieredCostModel()` default-constructed, exactly as `execution/fmp_paper_broker.py` does. Paper fills at FMP last-trade `price`, then deducts `calculate_cost(...)["total_dollars"]` as cash. Regular session: half-spread by tier + 5 bps market-order slippage + sell-side SEC/TAF. Extended session: `spread_paid=True` (fill at the real ask/bid; modelled spread/slippage 0). Unknown market cap → `UNKNOWN_MARKET_CAP_TIER` (`large_cap`). | Call it; never re-implement. |
| Session clock | `shared/market_hours.py::paper_session(ts, regular_open=offline_us_market_open(ts))` — the paper ledger's own clock, no network. | regular / extended (pre, post) / other (overnight, weekend, holiday). |
| Reference price | No bid/ask history is archived anywhere (the extended-hours quote book is live-only). FMP `/historical-chart/{1min…1hour}` via `data/fmp_client.py::intraday` (only `1hour` live-probed on Starter). | Last completed bar's close at or before the fill ("last trade"), or the mid of an operator-supplied bid/ask quote file when present. |
| Bootstrap | `validation/lab_stats.py` (moving-block, daily, MIN_OBS 60), `validation/cluster_bootstrap.py` (clustered). Neither fits independent per-fill bps. | Small seeded iid percentile bootstrap of the mean, local to the new module (documented why). |
| Isolation guard | `tests/test_broker_fills_store.py` forbids `sizing/*.py`, `execution/*.py` importing the store. | New code lives in `validation/` + `scripts/`; the core module doesn't import the store at all. |

## Scope

READ-ONLY analysis tooling. Changes no fill, cost, sizing or trading behaviour; writes no store
(not `broker_fills_store`, not the paper ledger, not `transactions_store`). Nothing real-money.

## Design

1. `validation/paper_cost_calibration.py` (pure, no I/O):
   - `resolve_reference(fill_ts, bars, quotes, interval, max_age)` → `Reference` (price, kind
     `"mid"`/`"last_trade_bar_close"`, ts, age) or an unmeasured reason. Quote mid first, else bar
     close of the last bar whose end ≤ fill time. Never a bar that ends after the fill (no peek).
   - `measure_fill(...)` → `FillCalibration`: realized bps = side_sign·(fill − ref)/ref·1e4
     (positive = cost to us); model tier/spread/slippage/fees/total from `TieredCostModel`;
     comparable "model implicit" = half-spread + slippage (regular); extended = quote half-spread if a
     quote exists, else None ("paper uses the live bid/ask, not archived"); other session = None
     ("paper has no overnight session"). A reference that disagrees by > `max_abs_deviation_bps`
     (default 500) is unmeasured, listed, excluded.
   - `aggregate(...)` by all / tier / side / session / order size (notional <$1k, $1k–10k,
     $10k–100k, ≥$100k): n, median, IQR, mean ± 95% bootstrap CI of realized; median model; gap
     (realized − model) mean ± CI; verdict: n<10 "too few fills"; CI of gap > 0 "model too cheap";
     < 0 "model too expensive"; else "within noise".
   - `render_markdown(report)`.
2. `scripts/paper_cost_calibration.py` CLI (`python -m scripts.paper_cost_calibration --help`):
   fills from the store (read-only) or `--fills-json`; bars from `--bars-dir` (offline CSVs) or
   `--fetch` (FMP intraday, read-only); quotes from `--quotes-csv`; market caps from
   `--market-caps` or `--fetch` (current FMP quote cap, labelled not-as-of-fill). `--out PATH` or
   stdout. `--order-type` (default market; Robinhood fills carry no type).
3. Tests `tests/test_paper_cost_calibration.py`: synthetic fixture with planted slippage per bucket,
   unmeasured cases (no bars, stale bar, implausible reference), sign convention, no-peek, verdict
   thresholds, CLI end-to-end offline, CLI never writes a store (readonly store + write-method
   patch), help text.

## Documentation step

- `docs/architecture/execution.md`: new section "Paper cost calibration vs real fills".
- `docs/HOW_TO_GUIDE.md`: how-to under §11 Paper Trading Workflow.
- `CLAUDE.md`/`AGENTS.md`: no rule/command changed → not touched (stated reason).
- PR body: exact command for the operator's Mac.

## Verification

`pytest tests/test_paper_cost_calibration.py tests/test_broker_fills_store.py`, then
`.venv/bin/python scripts/local_ci.py --profile quick`; regenerate `docs/settings_*` if stale.

## AGENT HANDOFF NOTES

- No settings added; no defaults changed; no runtime path imports the new modules.
- Intraday bar timestamps are assumed to be US/Eastern, labelled by bar START (FMP convention; the
  intraday shape was never live-probed). `--bars-tz` / `--bar-label` make both explicit.
- Next step after the operator runs it on the Mac: if a bucket is "model too cheap" with n ≥ 10,
  open a separate PR to retune `spread_bps_by_liquidity` / `slippage_bps_market_order` — that is a
  paper-behaviour change and needs its own plan.
