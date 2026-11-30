# Google Trends incremental refresh: task tracker

Plan: `.claude/google_trends_incremental_refresh_implementation_plan.md`

- [x] Verify the phase-lock fix (PR #1215) with the 7-day check; record results and the capacity limit in
      `docs/known_issues/google_trends_rate_limit_phase_lock_2026_11.md` (2026-11-30)
- [x] Draft the implementation plan
- [x] Operator review of the plan: flag default off, full re-download every 14 days, low-volume terms out of scope (2026-11-30)
- [x] Store: batch kind via `inc-` id prefix (no migration), `last_full_completes`, `complete_incremental_batches_since`, prune per kind
- [x] Stitcher: `splice_newest_window`
- [x] Daemon: choose full vs incremental per term (staggered full period); incremental path
- [x] View/API/webapp: `incremental` block, `batch.kind`, recompute-check scope, notice + mock parity, browser check
- [x] Settings: three new fields (liveness file not regenerated; census/liveness tests pass)
- [x] Tests (stitcher, store, daemon incl. 109-term capacity simulation, view, webapp)
- [x] Docs: signals/google_trends_asvi.md, architecture/data-layer.md, HOW_TO_GUIDE.md, known-issue doc
- [ ] `make local-ci`, walkthrough, PR
