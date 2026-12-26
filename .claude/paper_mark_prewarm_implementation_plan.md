# Paper mark prewarm: implementation plan

**Problem (measured 2026-12-23, FMP ledger and cycle profile).** The Strategy step's `post` bucket takes 16-30 s in
every regular-hours cycle. It is `_paper_account_equity()` waiting on one FMP `/quote` per open paper symbol.

**Change.** Start those same requests in a background thread when `RunPipelineStep` begins (first shipped at
`ForecastingStep`; moved earlier after measuring). The steps before Strategy are CPU work with almost
no FMP traffic. The existing cycle quote reuse window hands the quotes to the marking step.

**Rejected.** More parallel requests (the plan's rate limit is the bound, not latency). Valuing the account from the
dashboard's `Price` (heat's denominator would stop matching the order-time risk gate's equity). Prefetching the
advisory step's quotes as well (they set the Robinhood queue's decision price, so that is Kevin's call).

**Risk.** Marks one to two minutes older inside a window the operator already approved (480 s). Fills are unaffected.

**Docs.** `docs/FMP_INTEGRATION.md` §32. CLAUDE.md: no rule changed.

**Tests.** `tests/test_paper_mark_prewarm.py`, plus the existing production-step, paper-store and quote-reuse files.
