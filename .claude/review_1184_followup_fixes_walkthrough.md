# Review #1184 follow-up fixes — walkthrough

Source: the 2026-11-18 `/code-review` of `bad24fb` (#1184), with nine findings. A team of four agents
fixed them, each owning disjoint files. Opus handled the two judgment-heavy tasks (A: FRED/kill
switch, B: dividend-growth maths) and Sonnet the two mechanical ones (C: DPH/price chain, D: regime
explainer). Plan: `.claude/review_1184_followup_fixes_implementation_plan.md`.

## 1. FRED read the oldest observation (severe) — Agent A
`get_series(id, limit=N)` went to FRED with its default `sort_order=asc`, so it returned each
series' **first** observation. T10Y2Y ≈ 1976, HY OAS ≈ 1996, UNRATE 1948, VIX 1990 and SAHMREALTIME
1959 fed `MacroEconomicDTO`, so the rules-based kill switch and regime ran on decades-old benign
values. The fix is `data_engine.py::latest_finite_fred_observation()` (`limit=10,
sort_order="desc"`, newest finite value, as-of = that value's date), used for all five reads
including `macro_engine._calculate_sahm_rule_detailed`. Write-up:
`docs/known_issues/fred_limit_one_oldest_observation_2026_11.md`.

## 2. NaN read as "available" (fail-open) — Agent A
A core series with no finite value in the window is now a failed fetch (fabricated keys / fallback),
never a NaN in the snapshot. `macro_engine.is_finite_macro_value()` makes
`macro_killswitch_data_unavailable` and `run_macro_killswitch` treat NaN / inf / non-numeric as
missing, so they fail closed.

## 6. Side-channel race — Agent A
`DataEngine.fetch_macro_raw_snapshot()` returns a frozen `MacroRawSnapshot(values, fabricated_keys,
as_of)`, which `build_macro_dto` reads. The old attributes and delegates are unchanged for other
callers. Still open: `production_steps`, `main_orchestrator` and `investyo_mcp_server` still use the
attributes.

## 7. Test fakes ignored `limit`/`sort_order` — Agent A
The FRED fakes now store ascending history and honour `sort_order`/`limit` like the API. One test
shows a bare `limit=1` returning the 1976 value.

## 4. Dividend growth rate (DGR) biases — Agent B
The calendar-year CAGR is replaced by a trailing-12-month comparison: TTM anchored at the last
payment versus the TTM N ≤ 5 years earlier, with each window required to hold exactly the inferred
payments a year. A partial first year, specials or gaps give NaN, and so does a stale payer (more
than 1.5 intervals + 30 days since the last payment). `as_of` excludes future-dated entries, and a
perturbation test proves it is lookahead-free. Before vs after: a Q4-2021 initiation 0.15 (clamped)
→ 0.05; a payer suspended in 2023 −8.6% → NaN.

## 5. NaN price blocked the fallback — Agents B (DTO) and C (processing)
Both price chains now pick the first finite, positive candidate (`FundamentalDataDTO.is_reported`).
A NaN `currentPrice` no longer hides a measured `previousClose`, and nothing falls back to a $0 price.

## 3. DPH percent auto-rescale — Agent C
Removed. With dollar input it multiplied by price again: a $6 dividend on $10 read as about 13 years
instead of 2.

## 8. Duplicated `_finite` — Agent C
There is now one module-level `_finite_or_none` in `processing_engine.py` (it reuses `is_reported`);
the per-ticker closure is gone.

## 9. Double as-of normalisation — Agent D
`_macro_inputs_as_of` passes through `MacroEconomicDTO.macro_data_as_of`; the DTO is the only
normaliser.

## Noticed, not fixed (outside scope)
- No staleness bound on the newest FRED value. The as-of dates are reported, but no gate acts on them.
- `processing_engine`: `dto.pe_ratio or 0` / `pb_ratio or 0` and `debt_to_equity_raw` `x/100 if x`
  treat NaN as truthy.
- `from_raw_dict`: `current_ratio` can be None (not NaN) when the key is present with a None value.
- `test_live_queue_scoring_parity_phase1` fails on some `PYTHONHASHSEED`s from a ~1e-15 summation-order
  difference (reproduces on a clean HEAD); it needs a tolerance.

## Verification
The agents' targeted runs: A 159 + 948 + 408 passed, B 460 passed, C 206 passed, D 38 passed.
`make ci`: see the PR.
