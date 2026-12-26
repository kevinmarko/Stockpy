# Paper mark prewarm: tasks

- [x] Confirm the cause in the FMP ledger (107 `/quote` in 29 s, all from `pilots.price_provider`)
- [x] `_start_paper_mark_prewarm` and `PaperAccountStore.marking_symbols`
- [x] Tests, including one through the real price provider (each symbol asked once)
- [x] Docs
- [x] After deploy: `post` 29.5 s to 0.3 s, no symbol asked twice, but `pre_compute` rose to 64 s (quotes overlap it)
- [x] Start at `RunPipelineStep` instead of `ForecastingStep`, so the quotes finish before Strategy begins
- [x] After that deploy (14:03 and 15:03 ET): `pre_compute` 53.1 and 51.1 s, `post` 0.26 and 0.27 s, no symbol asked twice
