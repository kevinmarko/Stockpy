# FMP PR 6 task tracker

Plan: `.claude/fmp_pr6_analyst_counts_and_trim_implementation_plan.md`. Doc section: `docs/FMP_INTEGRATION.md` §19
(§17 is PR 5, §18 is the insider-stats honesty PR). Operator decisions of 2026-12-01 override the plan where they differ
(see the walkthrough, "Where the plan was changed").

- [x] A. `analyst_history` keeps the five grade counts and the consensus label (nullable columns, in-place migration,
      `get_analyst_grade_history`, feed + `_apply_fmp_analyst` pass-through)
- [x] A. `analyst_revisions snapshot` skips symbols the daemon stored today; `report` merges the daemon rows
- [x] A. forward-archive source-text guard (`signals/`, `dto_models.py`)
- [x] B. one memoised `/earnings` payload per (symbol, limit), per-key lock, failures never memoised
- [x] B. `FMP_EARNINGS_FETCH_LIMIT` (default 12) on the feed, news-catalyst fallback and `catalyst_calendar`
- [x] B. order guard (`data/fmp_recent_rows.py`), no latch
- [x] B. memo registered in `tests/_process_global_caches.py`; stale comment at the feed's call site corrected
- [x] C. `fmp_client.dividends(limit=)`, corporate-actions window, `FetchMemo` widest payload, catalyst calendar limit
- [x] C. `FMP_DIVIDENDS_RECENT_LIMIT_ENABLED` (default on); static cache keeps full history
- [x] D. economic-calendar cache 1 h to 12 h
- [x] D. `shares-float` removed from `get_fundamentals` (operator decision), tests updated
- [x] Settings: `settings.py`, `shared/env_io.py` `ALLOWED_KEYS`, `pilots/settings_domains.py`; census and liveness tests pass
      unchanged (nightly owns the generated files)
- [x] Docs: `docs/FMP_INTEGRATION.md` §19 (+ §15 pointers), `docs/architecture/data-layer.md`,
      `docs/architecture/testing.md`, `docs/FMP_API_USAGE_GUIDE.md` M12 and M15
- [x] Fail-on-`origin/main` proof for every new test file (64 of 93 tests fail or error there)
- [x] Targeted tests, then the full `scripts/local_ci.py` (touches `tests/_process_global_caches.py`)
- [x] Rebased onto `origin/main` (72f51134, PR 5), conflicts only in the two registries, both sides kept
- [ ] Push `fmp-pr6-analyst-counts-and-trim` (no PR opened; the coordinator decides)
