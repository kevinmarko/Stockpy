# Stand-in and unit-mix-up sweep 2 — task tracker

Plan: `.claude/stand_in_and_unit_sweep_2_implementation_plan.md`.
Walkthrough (what changed and why): `.claude/stand_in_and_unit_sweep_2_walkthrough.md`.
Branch: `callingallships/epic-cerf-9sbomj`.

## Scope approved by the operator

- [x] Areas A+B+C+D, one PR on one branch, one commit per area.
- [x] A missing HMM probability or a crashed MetaLabeler sizes new BUYs at zero (fail closed).
- [x] Start-of-day equity saved once per ET session; missing -> block BUYs, allow sells.
- [x] FMP for every feature-code data path, `FMP_FALLBACK_ENABLED` stays on.
- [x] "Fix all issues and bugs found": every follow-up from the agents and reviews.

## Areas

- [x] Area 2 — data layer (real yield, dividend window, EDGAR TTM, D/E migration, bars re-backfill)
- [x] Area 6 — FMP-first provider for every former direct-yfinance call site
- [x] Area 5 — APIs, MCP and webapp: null for unpriced/unfilled, not $0 / -100%
- [x] Area 3 — scoring and forecasting (unbiased ranks, RS-vs-SPY by date, RS slope, Monte Carlo, news_catalyst)
- [x] Area 1 — sizing, risk and execution (Kelly rows, heat ÷ equity, unmeasured sizing, daily-loss fail-closed, paper fees, unknown cost basis)
- [x] Area 4 — validation (horizon annualization, effective T, family DSR, trading-day purge, one Sortino formula, NaN stand-ins)

## Follow-ups found while merging

- [x] SNEQR EDGAR inputs from one twelve-month period
- [x] Research engine `real_yield` default NaN
- [x] Fundamentals $0 price -> NaN; Coppock / Chandelier / rs_slope stand-ins -> NaN
- [x] Registry CPCV horizon, flat-panel T, CPCV report frequency, WFE, DSR higher moments
- [x] Multifactor z-scores independent of universe row order (parity flake)
- [x] Webapp Forecast Backfill accuracy/AUC may be null

## Verification and merge

- [x] Targeted tests after every change
- [x] Browser check: Forecast Backfill null AUC "—"; macro dashboard 4 rows, OAS omitted; no console errors
- [x] Merge main three times (#1185/#1187/#1188, #1186/#1191, #1189/#1190/#1193), conflicts resolved to both sides' intent
- [ ] `make local-ci` green on the final tree (result table in the PR)
- [ ] PR opened, merged, local main synced

## Left for the operator

- [ ] Restart the daemon; watch the first cycles for zero-sized/blocked BUYs (cause is logged)
- [ ] Re-run the affected validations and `scripts/train_lgbm.py`
- [ ] Optional: EDGAR TTM re-backfill and fixture regeneration
- [ ] Decide whether `calculate_leverage_distress_factor` should return NaN (not 0.5) for a missing D/E
