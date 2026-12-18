# Batch review 29 fixes: implementation plan (2026-12-18)

Scope: the verified findings of batch review 29 (PRs #1701, #1703, #1583, #1704, #1709, #1710, #1711, #1712).
Full table and evidence: `docs/known_issues/batch_review_29_fixes_2026_12.md`.

## Fix in this PR (both in `data/eod_bar_store.py`)
1. **br001**: `_nyse_closures` logs one WARNING per process when the NYSE calendar is unavailable
   (module flag `_NYSE_CALENDAR_WARNED`, classified `_WARN_ONCE` in `tests/_process_global_caches.py`).
   The weekends-only fallback is unchanged.
2. **br003**: `_non_session_dates` matches holidays on the wall date of a tz-aware index and returns dates
   in the index's own tz, so `_drop_non_session`'s `isin` keeps matching.

## Not changed (reasons in the doc)
br002 (unreachable on the live store), br005 (at-least-once is documented), br006 (honest NaN + WARNING).

## Open
- br004: the operator's design choice (keep failed live watch-alert pushes in the outbox?).
- br007: L2 `share_count` computed twice per name-month; a speed follow-up once an L2 build is measured.

## Tests
`tests/test_eod_bar_store_non_session_bars.py`: one test per fix, each failing on `bed42749`.

## Gate
Runtime code plus shared test infra (`tests/_process_global_caches.py`), so the full `make local-ci`.

## Docs
The new known-issues doc, its row at the top of `docs/known_issues/README.md`, and these three artifacts.
No CLAUDE.md, architecture or signal doc changes: no rule or behavior on a live path changed.
