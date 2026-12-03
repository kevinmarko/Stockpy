# Batch review 20 fixes: implementation plan

Scope: four code fixes from the verified spec (br001-br004), twelve doc rows.

1. br001: `canonical_symbol` moves to `data/split_calendar.py`; `splits_between` canonicalises both sides; `execution/paper_corporate_actions.py` re-exports it.
2. br002: `_day_rows` takes `_LOCK` without blocking when `allow_fetch=False`; held lock = unknown (None).
3. br003: `parse_rows` counts dropped rows and logs one WARNING per parse.
4. br004: locked module set of (canonical symbol, ex-date) so a repeated calendar/`/splits` disagreement warns once; registered in `tests/_process_global_caches.py`.

Tests first, in `tests/test_split_calendar.py`, `tests/test_split_basis.py`, `tests/test_paper_corporate_actions.py`; each fails on origin/main.

Documentation: `docs/known_issues/batch_review_20_fixes_2026_12.md` and its row in `docs/known_issues/README.md`. CLAUDE.md and AGENTS.md are untouched (no rule, command or top-level fact changed).
