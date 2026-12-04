# Forecast-ledger prefetch speed: implementation plan

Goal: make the per-cycle forecast-ledger prefetch (gate, MC band calibration, four skill-weight horizons)
fast with bit-identical output. Performance only; no change to reads, lookbacks, `min_obs`, cutoffs, models.
No cross-cycle caching (needs its own key; out of scope).

1. Profile on the 260-symbol / 749k-row synthetic repro; record per-function baseline.
2. Parse the day text once per frame (`_DayCalendar`), cache `BDay(h)` due dates per horizon, vectorise the
   non-overlap count on day positions.
3. Gate: run collapse, maturity cut and naive pairing once for all symbols (`_naive_gate_bulk`), score on
   columns (`_skill_stats_from_columns`).
4. Skill weights: one frame for all symbols, sorted-slice walk instead of `groupby` frames.
5. Band calibration: per-(day, h) maturity cache, rows grouped by horizon once per symbol.
6. Keep the per-symbol code as the fallback for anything not provably identical.
7. Tests: oracle equivalence (old code inside the test module), fallback shapes, lookahead perturbation.
8. Documentation: `docs/known_issues/forecast_ledger_prefetch_slow_2026_12.md` and its README row. No
   CLAUDE.md/AGENTS.md change (no rule, command or top-level fact changed); no signal or architecture doc touched.
