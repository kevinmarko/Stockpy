# Walkthrough: make the locked naive gate visible (2026-12-20)

## What we found
`scripts/forecast_skill_report.py --gate` plus a read-only query on the live ledger (operator's Mac):

- h=10 gated rows: 7,046 naive fallbacks, 63 with 1 model, 97 with 2, 65 with 3. h=30: 12 rows ever admitted
  anything. h=60/90: none.
- Every admission is dated 2026-10-19 → 2026-11-19. From 2026-11-20 on, zero admissions, while the gate kept
  recording 250–300 symbols a day.

The cause: the 2026-11-19 review (finding 12) switched the gate's `min_obs` test from daily scored pairs to
`n_eff`, non-overlapping outcomes. `FORECAST_NAIVE_GATE_MIN_OBS` stayed 60. One non-overlapping h-day outcome
completes at most every h trading days, so 60 needs about 600 trading days of matured h=10 forecasts. The ledger's
matured history starts 2026-07-10 (n_eff ≈ 11 at h=10), so the gate cannot admit before about late 2028.

It costs little today: on 3,243 matured h=10 days, naive 0.0450 median |log error|, gated_blend 0.0455, blend
0.0475.

## What changed (operator's option 1: keep the threshold, make the lock visible)
- `scripts/forecast_skill_report.py`: `gate_lock_status()` reads the same `naive_gate_stats_many` stats the live
  gate reads, for every symbol forecast at the horizon in the window, skipping retired and blend-ineligible models.
  It returns symbols ready (`n_eff >= min_obs`), the best `n_eff` (symbol, model), unreadable symbols (never counted
  as zero) and the earliest possible admission (as_of + h business days per missing outcome; a lower bound).
  `render_gate_text` prints one `gate lock:` line per horizon: LOCKED / OPEN / unknown. `build_gate_report` takes
  an optional `as_of`.
- Wording: the setting description (`settings.py`), the `shared/env_io.py` comment, both glossaries
  (`shared/help_content.py`, `webapp/src/help/helpContent.ts`) and the Forecasts screen's gate line
  (`webapp/src/screens/ForecastViewer.tsx`) say "non-overlapping outcomes" instead of "scored pairs".
- Tests: `tests/test_forecast_rebuild_f3.py::TestGateReport` gains the locked, open and unreadable cases; the two
  webapp tests pin the new wording.
- Docs: `docs/known_issues/forecast_review_2026_12_fixes.md`, `docs/architecture/signal-engines.md`,
  `docs/FEATURE_TIER_HISTORY.md`.

No forecast, gate decision, setting value or paper behaviour changes. No default changed.

## Not done (open options)
- Re-tune `min_obs` to the n_eff scale (~12–15), or replace the count with an overlap-aware (HAC) test.
- Deploy #1730–#1733 to the Mac's live checkout (it is at #1729).
