# Prophet forecast reuse: implementation plan (2026-12-23)

**Evidence.** Live log, 12-22 07:58 to 12-23 08:04 ET, 253 symbols, 8 workers: Prophet is 34-38 of the 76-83
worker-seconds in every normal forecasting step, and up to 1218 s when the Mac is short of memory. The model is already
cached per bar, so what repeats is `predict()`, on a model and future dates that have not changed.

**Change.** `ForecastingEngine.run_prophet_forecast` saves the forecast in the pickled artifact and returns it when that
artifact is reused. The rules for when a model is reused (same last bar, `FORECAST_MODEL_RETRAIN_DAYS`) do not change.

**Unchanged.** The weight (0), the ledger, the blend, the fit, `persist=False`. No setting or default changes.

**Behavior differences.** The bounds stay fixed within a bar instead of being resampled each cycle. A model whose
predict raises is no longer saved, so the next cycle refits it.

**Tests.** `tests/test_forecast_model_persistence.py::TestProphetForecastSavedWithModel`.

**Docs.** `docs/architecture/signal-engines.md`; `.env.example` (two Prophet values did not match the code defaults).
