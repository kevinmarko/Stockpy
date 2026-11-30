# Google Trends incremental refresh: task tracker

Plan: `.claude/google_trends_incremental_refresh_implementation_plan.md`

- [x] Verify the phase-lock fix (PR #1215) with the 7-day check; record results and the capacity limit in
      `docs/known_issues/google_trends_rate_limit_phase_lock_2026_11.md` (2026-11-30)
- [x] Draft the implementation plan
- [x] Operator review of the plan: flag default off, full re-download every 14 days, low-volume terms out of scope (2026-11-30)
- [ ] Store: `kind` column + migration, `record_batch(kind=)`, `last_full_completes`, prune per kind
- [ ] Stitcher: `splice_newest_window`
- [ ] Daemon: choose full vs incremental per term; incremental path
- [ ] View/API/webapp: `incremental` block, recompute-check scope, one UI line + mock parity
- [ ] Settings: three new fields; regenerate `docs/settings_liveness.json`
- [ ] Tests (stitcher, store, daemon incl. 109-term capacity simulation, view, API, webapp)
- [ ] Docs: signals/google_trends_asvi.md, architecture/data-layer.md, known-issue doc
- [ ] `make local-ci`, walkthrough, PR
