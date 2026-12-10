# Batch review 28 fixes: implementation plan

Scope: the eleven verified findings of batch review 28 (PRs #1692, #1693, #1694, #1697, #1698, #1699, #1700),
all minor; br007 is a follow-up, not fixed here.

1. br001 (`data/eod_bar_store.py`): split `_ensure_outcomes` out of `ensure()`; `run_job` calls it and builds
   the one manifest, with `ensure`'s `sqlite3.Error` to `EodBarsUnavailable` mapping.
2. br002 (`llm/cache.py`): `cache_put` drops entries with a parseable `stored_at` older than
   `CACHE_RETENTION_DAYS` (7); unreadable timestamps are kept.
3. br003 (`llm/commentary.py`, `watch_engine.py`): the dispatcher resolves the alert provider once per batch
   and passes `provider=` to `generate_alert_commentary`; `None` keeps per-call resolution.
4. br004 (`execution/lab_sleeves.py`): in-band trims only when must-trade buys exceed `NOTIONAL_TOL`, stop at a
   shortfall within `NOTIONAL_TOL`. Paper-lab behavior change.
5. br005/br012 (`data/cross_process_throttle.py`): credit the time blocked on the file lock against `min_wait`.
6. br006 (`docs/known_issues/README.md`): fix the batch review 16 row.
7. br008/br009 (`watch_engine.py`): resize the dispatcher semaphore at batch start; read `is_set()` once.
8. br010 (`execution/fmp_paper_broker.py`, `execution/order_manager.py`): an unreadable ledger rejects as
   "participation cap unavailable (...)", which the OrderManager prefix match leaves at ERROR.
9. br011 (`data/edgar_fundamentals.py`, `scripts/backfill_edgar_fundamentals.py`): `get_cik_status`.

Tests: one failing-first test per finding (see the walkthrough). Docs: `docs/known_issues/batch_review_28_fixes_2026_12.md`
and its README row (no `CLAUDE.md`/architecture change: the lab README and `docs/architecture/execution.md` already state
the in-band-trims-fund-entries rule that br004 restores). Gate: targeted tests plus
`make local-ci ARGS="--profile quick"`. Defaults changed: none; paper behavior changes are listed in the PR.
