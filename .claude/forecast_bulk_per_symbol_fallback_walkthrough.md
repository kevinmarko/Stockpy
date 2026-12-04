# Walkthrough: forecast-ledger bulk path falls back per symbol (br007) + memory measurement (br008)

Plan: `.claude/forecast_bulk_per_symbol_fallback_implementation_plan.md`. Detail and numbers:
`docs/known_issues/forecast_ledger_prefetch_slow_2026_12.md` ("Follow-up"). Defaults changed: none.

## What changed

- `forecasting/forecast_tracker.py`
  - `_naive_gate_one_symbol`: the pre-#1656 per-symbol body of `naive_gate_stats_many`, extracted unchanged. It is
    now the single reference copy: `naive_gate_stats_many`'s frame-wide fallback and the new rescue both call it.
  - `_naive_gate_bulk`: a degenerate price ratio (`_FastPathUnavailable`) no longer returns `None` for the whole
    frame. The symbol is recorded, skipped for the remaining horizons, and after the loops replaced as a whole by
    `_naive_gate_one_symbol` on its own rows (ledger-read order). Everyone else keeps the bulk result. One WARNING
    names the rescued symbols. Frame-shape declines (non-ISO day text, non-float64 columns) still return `None`.
  - Nothing else: `get_skill_weights_many` and `mc_band_calibration_many` have no ratio trigger (audited).
- `tests/test_forecast_tracker_prefetch_speed_2026_12.py::TestPerSymbolFallback` (7 tests).
- `.claude/forecast_bulk_per_symbol_fallback_memory_probe.py`: seeded live-shaped ledger + fresh-subprocess
  measurement (cloud container only).
- Docs: the prefetch known-issue follow-up section; `batch_review_22_fixes_2026_12.md` rows br007/br008 and footer.

## Why it is exact

Every key and join in the bulk gate includes `symbol`, so a symbol's result depends only on its own rows. The rescue
runs the old code itself on that symbol, so whatever the old code did, it still does: overflow stays an `inf`
per-row error (a loss), underflow (`math.log(0.0)` raises) stays the whole-symbol error shape, including horizons
that scored fine. A correction made while testing: overflow does NOT make the median `inf` (only if most pairs
overflow); the plan said it did, the test caught it, the doc states the real behaviour.

## Evidence

- Tests were written first (commit b1b258ee): five rescue tests fail on the unmodified code (all nine symbols with
  rows took the per-symbol path), the clean-ledger case and the skill-weight pin pass on both.
- Probe ledger: 1,231,083 completed rows (live 1,229,221), 752,933 read by the 260-symbol gate.
  Gate with one overflowing symbol: 18.70 s before, 6.70 s after (clean: 7.47 s, 6.80 s).
- Memory (bulk path over the old per-symbol path): +247 MB at the 260-symbol read, +422 MB at the all-symbol bound;
  the six prefetch calls peak at the gate's peak (no stacking). Decision rule fixed beforehand (300 MB / 1 GB):
  not met, nothing reduced.

## Calls worth a second look

1. Skill-weight shape-based declines (non-ISO day text) were left whole-frame: unreachable from the tracker's own
   writers, measured cost about +6 s a cycle at worst.
2. 247 MB is close to the 300 MB line; the cheap next steps are listed in the doc, not done.
3. The probe's ledger is synthetic and its total row count (3.0M) is above the live 2.56M; completed rows, which
   are what is read, match.
