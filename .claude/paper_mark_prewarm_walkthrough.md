# Paper mark prewarm: walkthrough

- `pipeline/production_steps.py`: `_start_paper_mark_prewarm(ctx)`, called at the start of `ForecastingStep.run`. The
  thread runs in a copy of the caller's context, because the reuse window is a context variable and a plain thread
  would not see it.
- `data/paper_account_store.py`: `_marking_symbols()` now holds the "which quotes mark these positions" rule for both
  the marking path and the new `PaperAccountStore.marking_symbols()`. The two sets must match exactly:
  `price_provider` lets a second caller join a running fetch only for the same symbol set.
- Marking itself did not change. It still fetches anything the prewarm missed.
