# Four improvement areas — implementation plan (2026-11-23)

Source: four read-only analyst reviews run 2026-11-23. They covered paper-pipeline economics,
PRs #1286 and #1284, daemon reliability (logs from 11-20 to 11-23), and the scoring/forecast path.
GitHub had no open issues or PRs, so the open items come from `docs/known_issues/` and the live logs.
Everything below is a bug fix or an enhancement of existing behaviour, which the feature freeze allows.
Each area is its own branch and its own PR.

## Operator decision needed before 09:30 ET today (no code)
**What will happen:** the ATR stop (`PAPER_PIPELINE_ATR_STOP`, 2.5×) is wired correctly but has never
fired in-hours. On the first regular-hours cycle it will close 4 of the 5 legacy positions:
- PBF 61.46 vs a 66.92 stop
- MPC 367.19 vs 422.94
- DIV 18.19 vs 18.34
- SHEL 93.58 vs 101.59

None of these positions has `atr_at_entry`, so the stop uses today's wider ATR.

**Effect:**
- about −$2.2k more realized loss;
- the closed count goes from 26 to 30, which reaches the freeze minimum through gap-stops;
- the cold-start probe then switches off.

**Your options:** accept this, or pause it (raise the ATR multiple in the runtime-flags store, or
exclude the four gap-stop closes in `EXCLUDED_TRADES` after the fact).

## Area 1 — Forward-test sleeves and the risk gate (PR `fix-sleeve-short-risk-gate`)
1. **HIGH:** `execution/risk_gate.py` applies its risk-increasing checks only to BUY orders. Those checks
   are soft halt, max size, heat, daily loss, macro kill switch and HMM.
   - Opening a sleeve short (a SELL with `allow_short`) skips all of them.
   - Covering a short (a BUY) can be blocked by them.
   - Fix: add `_increases_risk(intent, ctx)`. It is true for a SELL with `allow_short`, and for a BUY
     that does not reduce an existing short of the same strategy_id and symbol. Use it in place of
     `side == BUY`.
   - main_pipeline is long-only, so its behaviour does not change.
2. Two tests in `tests/test_forward_test_sleeves.py` depend on the time of day: they fail outside
   regular hours because the real gate checks market hours. Pin `NOW` to a regular-hours timestamp.
3. A flip whose close fills but whose open is rejected counts as "traded this session". The sleeve is
   then flat until the next session. Fix: allow a retry when the last order of the session was rejected.
4. `run_forward_tests` does synchronous SPY fetches and store reads inside `async def`. Move them into
   `asyncio.to_thread`, and cache the SPY top-up per session date.
5. Short-sale proceeds are pooled with main_pipeline's cash. Reserve the sleeves' short collateral out
   of the cash main_pipeline can spend.

## Area 2 — Advisory honesty on the live-queue path (PR `fix-advisory-fallback-and-macro`)
1. **CONSTRAINT #4:** `engine/advisory.py:1108` fills in invented "RISK ON" macro values (VIX 18, Sahm 0)
   when `macro_dto` is None. The MCP `get_recommendation` tool, the metrics API and LLM commentary all
   reach this. Fix: build the DTO through `build_macro_dto()`. If that fails, use
   `data_unavailable=True`, which fails closed, and add the flag `macro_unavailable`.
2. The holding overlay (Case A full exit, and the bullish boost) acts on forecasts already disclosed as
   fallbacks. Fix: require `forecast_is_fallback is not True` before setting either flag.
3. The advisory path reads the full closed-trades table once per symbol. Fix: use `cached_closed_trades`.
4. **Needs your separate sign-off (real money):** live-queue BUY sizing ignores the HMM regime multiplier,
   the meta-label composite and the cold-start scale-in. At HMM p=0.25, paper buys 1.25% but the
   Robinhood queue buys 5%. If you approve, it goes in this PR; otherwise it stays documented only.

## Area 3 — Sizing and P&L honesty (PR `fix-coldstart-kelly-cap-and-pnl-disclosure`)
1. The cold-start vol-target fallback (`strategy_engine.py:927`, `sizing/kelly.py` `_vol_fallback`) never
   applies `KELLY_CAP`. A low-volatility name sizes to `MAX_POSITION_WEIGHT` (1.0): CRAC is at 1.0
   today. The daily entry cap also ranks by Kelly, so at cold start it picks the lowest-volatility names
   first. Fix: `min(weight, KELLY_CAP)` in both fallbacks. This changes paper sizing.
2. `feature_freeze_status` reports realized P&L without entry costs for every trade closed before #1194.
   Fix: report `entry_costs_unrecorded` and label the P&L as gross of entry costs. No backfill, because
   that would mean fabricating the missing costs.
3. Edge Ratio (#1284) measures from raw fill prices against adjusted bars. Fix: skip any trade whose entry
   price falls outside the entry-day [Low, High], or anchor on the adjusted close on the entry day.
4. The queue drains at 2 orders/s, but the rate cap is 10 per minute, so refused intents are dropped.
   Fix: pace the drain at or below the rate cap.

## Area 4 — Daemon reliability (PR `fix-daemon-interval-wake-and-run-rows`)
1. Saving the same value through `set_interval()` still wakes the timer and restarts a full wait. After
   the first wait, changing the interval measures from "now". Fix: return early when the value is
   unchanged, and keep a monotonic `_last_tick` so that every wait is
   `clamp(interval - elapsed, 60, interval)`.
2. A cycle killed by a restart leaves no `pipeline_runs` row: 29 SIGTERMs in 3 days. Fix: write a
   RUNNING row at trigger time, and mark leftover rows `interrupted` on start.
3. Noise in the logs:
   - The stale `scan_candidates.json` warning (20.9 days old) is logged twice per cycle. Fix: one alert
     per day. Note that the 08:10 discovery task has not run since 11-02.
   - Read-only API engines warn on `live_trade_proposals` ("no such table") and on fundamentals
     write-back. Fix: create the table at setup, and skip write-backs when the engine is read-only.
   - The live sentiment-source config still lists `reddit`. That is your config to change.
4. A frozen-primary alert for symbols whose FMP bars stop advancing. ET has been stuck since 11-11.

## Verification
- Each PR: the targeted `tests/test_<module>.py`, plus new regression tests for every item.
- Before merging: `make local-ci` (one suite at a time), with the table pasted into the PR.

## Docs
- `docs/known_issues/daemon_timer_reset_on_restart_2026_11.md` and its README row: the store-path
  "Open" item is already fixed (#1281), so update the status.
- `docs/architecture/execution.md`: the risk gate's direction rule.
- `docs/known_issues/paper_pipeline_losses_regime_flip_entries_2026_11.md`: the live flag values and
  the KELLY_CAP fix.
- A new `docs/known_issues/advisory_invented_macro_defaults_2026_11.md`.
- In every PR body: the defaults that changed.
