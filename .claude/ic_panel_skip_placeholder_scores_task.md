# IC panel: skip placeholder module scores — task tracker

- [x] Add `SignalModule.is_missing_input` (default False)
- [x] Per-module overrides (macro_regime, timeseries_momentum, rsi2, xsec momentum, multifactor,
      sector_quality_rank, graham_value, dividend_quality, forecast_alignment, lgbm_ranker,
      news_catalyst)
- [x] `_module_score_rows` skips placeholders
- [x] Regression test fails before / passes after
- [x] Bit-identical final-score test
- [x] Known-issue write-up + README row
- [x] Targeted tests + quick local-ci gate
- [x] Walkthrough, draft PR
