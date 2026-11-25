# IC panel: skip placeholder module scores — task tracker

- [ ] Add `SignalModule.is_missing_input` (default False)
- [ ] Per-module overrides (macro_regime, timeseries_momentum, rsi2, xsec momentum, multifactor,
      sector_quality_rank, graham_value, dividend_quality, forecast_alignment, lgbm_ranker,
      news_catalyst)
- [ ] `_module_score_rows` skips placeholders
- [ ] Regression test fails before / passes after
- [ ] Bit-identical final-score test
- [ ] Known-issue write-up + README row
- [ ] Targeted tests + quick local-ci gate
- [ ] Walkthrough, draft PR
