# Plan: forecast-backfill meta-labelers get the thin-panel floor (r19-05)

Operator decision 2026-12-03: apply the #1637 floor (80% of the requested universe; >= 8 names for a
cross-sectional strategy) to `ml/forecast_backfill.py::AgenticForecastBackfiller` too. Training-only
refusal; no setting, no default change, no sizing/aggregator change. Tier: runtime (ml/), PR, draft.

## Shared helper
New `ml/meta_panel_floor.py`: `MIN_PANEL_COVERAGE = 0.80`, `MIN_CROSS_SECTIONAL_NAMES = 8`, pure
`panel_refusal_reason(signal_id_or_strategy, requested_symbols, surviving_symbols, *, cross_sectional)
-> Optional[str]`. Requested and surviving are de-duplicated; surviving is intersected with requested
(a survivor that was never requested cannot raise coverage); an empty request refuses (CONSTRAINT #6).
Message text is byte-identical to #1637's so its tests pass unchanged.
`scripts/train_meta_labelers.py` imports the constants and keeps `_panel_refusal_reason(signal_id,
universe, panel)` as a thin wrapper (`cross_sectional = signal_id in _CROSS_SECTIONAL_SIGNAL_IDS`,
surviving = `panel` keys). `ml/` never imports `scripts/`.

## Requested vs surviving (backfill)
- REQUESTED: the tickers the run was asked to train on = `self.tickers` as set in `__init__`
  (ml/forecast_backfill.py ~L130-175: explicit arg or tracked universe). `step_1_fetch_data`
  (L258) REMOVES every ticker it could not serve (`self.tickers.remove`, ~L336 and ~L395), so by
  step 5 `self.tickers` is already the survivor list. Fix: snapshot `self._requested_tickers`
  (ordered, de-duplicated) at the top of step 1 before any removal. Fallback when step 1 never ran
  (tests assign `engine.prices` directly): `self.tickers` + `self.dropped_tickers`.
- SURVIVING for a (model_type, horizon) combo: distinct `Ticker` index values of `clean_df` in
  `_build_training_set` (L904), i.e. symbols with at least one row having every resolved feature and
  the target non-NaN. This also catches symbols dropped in step 2 (history shorter than the window)
  and symbols whose signal/target is all-NaN for that strategy.

## Cross-sectional determination
Backfill strategies with meta_label_features: `timeseries_momentum` and `rsi2_mean_reversion`
(per-ticker `compute_vectorized`), `cross_sectional_momentum` (signals/cross_sectional_momentum.py:88
`pre_compute` ranks every name's 12-1m return on each date; `_run_cross_sectional_module`
ml/forecast_backfill.py ~L552) and `sector_quality_rank` (signals/sector_quality_rank.py:306
`pre_compute` ranks WITHIN sector peer groups, own `MIN_SECTOR_SIZE = 5`, ~L229/L265).
Decision: the 8-name rule applies to `cross_sectional_momentum` only (`CROSS_SECTIONAL_SIGNAL_IDS`, the
same id #1637 uses): its target ranks across the whole surviving panel. `sector_quality_rank` is a
two-phase module too, but its breadth rule is per sector group, so it gets the 80% rule only (and the
existing 6-name SNEQR end-to-end test keeps its meaning). A registry test pins both facts. Existing
tests that run `cross_sectional_momentum` on 4 names (end-to-end pipeline, retired options-flow) move to
8 names.

## Insertion point
`_build_training_set`, right after the existing `len(clean_df) < 30` branch (so a tiny frame keeps its
`insufficient_samples` reason) and before X/y are built. Returning None there means
step 5 never fits, never writes `backfill_diag_*.pkl`, never infers/checkpoints, never fills
`self.models`/`self._training_sets`, so step 7 (the only caller of `register_backfill_model`) skips it.
Refusal: one WARNING, `self._mark_eligibility(model_type, reason="thin_panel:<reason>")`, return None.
Existing pickle and registry row are never touched.

## Tests
- `tests/test_meta_panel_floor.py`: exactly 80%, just under, empty request, duplicates, 8-name rule only
  when cross_sectional, surviving not requested ignored, message parity with #1637.
- `tests/test_forecast_backfill.py` additions: thin combo (5 of 10) not trained/registered, eligibility
  reason recorded, pre-existing pickle + registry bytes identical; 9 of 10 control trains; cross-
  sectional below 8 names refused while timeseries_momentum trains on the same names.
- `tests/test_train_meta_labelers.py` unchanged.
- Fail-before against origin/main sources (helper tests cannot run on main).

## Docs
`docs/known_issues/meta_labeler_thin_panel_floor_2026_12.md` dated amendment; one line in
`docs/architecture/ml-and-reports.md`; index line in `docs/architecture/testing.md`; this plan plus
`_task.md` and `_walkthrough.md`. CLAUDE.md untouched (no rule/command change). No batch review 19 doc.
