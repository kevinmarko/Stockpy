# Paper-trade feedback loop fixes — walkthrough (2026-11-23)

## Why
A second-round maths review plus an independent audit of how the pipeline's own
paper trades feed back into sizing, scoring, signal weights, forecasting and ML
training found:

- **Kelly cliff at trade 30.** On 2026-11-16 the ledger held 23 trades (39% wins,
  +1% avg win, −8% avg loss). At 30 the point-estimate Kelly (≈ −4.5 → clamped 0)
  would zero every new BUY on paper *and* on the Robinhood queue, and the paper
  probe switched off at 30 too — an absorbing state (no trades → no new evidence).
- **Leaky evidence.** The paper→`trades` bridge was a deny list (a new id such as
  `mcp-agent` was bridged), MCP `execute_paper_trade` wrote straight into the
  Kelly ledger at a caller-supplied price, operator-excluded trades still counted
  for Kelly/Edge Ratio, and the ML `paper_*` features read every strategy.
- **Noisy scoring.** The realized Edge Ratio (edge_garch ±15, paper + live queue)
  fired from 3 trades, measured truncated holds against old entry prices,
  measured same-session holds on daily bars, and ignored vendor re-adjustment.
- **Display/measurement bugs.** Portfolio forecast skill weights pooled dollar²
  errors; post-mortem cost labels were stale; sleeves sized at yesterday's close.

## What changed (operator decisions: option (b), fix everything, raise the minimum)

| Area | Change |
|---|---|
| Evidence rule | `execution/model_trade_policy.py`: allowlist `MODEL_TRADE_STRATEGIES` (default `main_pipeline`), `EXCLUDED_TRADES` (moved here), no options. Used by Kelly, Edge Ratio, ML features, bridge. |
| Kelly (b) | `sizing/kelly.py::aggregate_kelly_lower_bound`: post-`KELLY_SAMPLE_START_DATE` (2026-11-17) model trades, bootstrap **5th-percentile** Kelly. Both copies (paper `StrategyEngine`, advisory/live queue) call it. True cold start unchanged; with history but a short post-cut sample both ramp by `n_sample/30` (`post_cutover_scale_in`). Breakevens are not loss samples. |
| Paper floor | `PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY` (on): after the cold start a measured-zero BUY still gets `PAPER_PIPELINE_PROBE_WEIGHT` — only when the Kelly ledger is readable with 30+ model trades. **Never on the live queue.** |
| Ledger | Bridge allowlist; MCP tool defaults to "Manual Trade" and refuses model ids (open and close). |
| Edge Ratio | Model trades only; skip truncated / same-session / scale-mismatched holds; min 3 → **10**; shrink toward 1.0 by `n/(n+10)`. |
| Dynamic weights | `MODULE_DEFINITION_CUTOVERS = {"edge_garch": "2026-11-24"}`. |
| ML | `paper_*` features strategy-filtered; P&L as return on notional; size dispersion as CV². |
| Observability | Portfolio skill weights from per-row squared log error, n_eff-weighted. Post-mortem `cost_basis` + renamed keys. |
| Sleeves | Sized at the live SPY quote (`FMPPaperBroker.get_live_quote_price`); skip without one. |
| Settings | `KELLY_SAMPLE_START_DATE` validated (ISO or empty); it and `MODEL_TRADE_STRATEGIES` are `.env`-only (`EXCLUDED_FROM_GUI`); the floor switch is a dangerous key. |

## How it was built
Foundation first (policy module + tests), then three parallel work packages in
isolated worktrees (Kelly/ledger, Edge Ratio/dynamic weights, measurement),
cherry-picked onto the branch, then an independent review of the combined diff.
That review found three real problems, all fixed in `6d9731cf`:
1. the date cut turned a measured-zero Kelly into **full vol-target on the live
   queue** → post-cut ramp;
2. the paper floor overrode a **fail-closed** zero (unreadable ledger) → floor
   requires measured ledger evidence;
3. the two evidence settings were GUI-writable with no validation → validator +
   `.env`-only.
Plus: cut-over moved to the first session after deploy, scale-free weights
reworked, cold-start count excludes `EXCLUDED_TRADES`.

## Operator notes
- **Restart the daemon** after merge so it loads the new code and settings.
- Expect edge_garch's ±15 to fire much less (min 10 measurable trades + shrinkage),
  and its dynamic-weight IC to read `immature` for a while.
- Kelly behaviour now: until 30 model trades are entered on/after 2026-11-17,
  paper sizes by the ramp (plus the floor), the live queue by the ramp
  (no floor). After that, the bootstrap lower bound decides.
- Not done (deliberately): per-module attribution of paper P&L, paper-vs-replay
  reconciliation, scheduled scoring of pending forecasts, feeding paper outcomes
  into signal weights or ML labels (new capability; needs hundreds of trades).
