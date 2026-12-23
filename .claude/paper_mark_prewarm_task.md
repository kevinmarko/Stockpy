# Paper mark prewarm: tasks

- [x] Confirm the cause in the FMP ledger (107 `/quote` in 29 s, all from `pilots.price_provider`)
- [x] `_start_paper_mark_prewarm` and `PaperAccountStore.marking_symbols`
- [x] Tests, including one through the real price provider (each symbol asked once)
- [x] Docs
- [x] After deploy: `post` 29.5 s to 0.3 s, no symbol asked twice, but `pre_compute` rose to 64 s (quotes overlap it)
- [x] Start at `RunPipelineStep` instead of `ForecastingStep`, so the quotes finish before Strategy begins
- [ ] After that deploy: `pre_compute` back to 43-56 s with `post` still near 0
