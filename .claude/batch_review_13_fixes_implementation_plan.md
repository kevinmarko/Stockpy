# Batch review 13 fixes: implementation plan

Source: the post-merge batch review 13 findings (br001-br019) for PRs #1561-#1566
and #1572-#1576, with the operator's triage notes. Each finding is checked
against current `origin/main` first; a wrong one is refuted with reasons.

## Scope

- br015: skipped (fixed in held PR #1575).
- Off limits (open PRs at the start): `validation/lab_*.py`, `execution/lab_*.py`,
  `scripts/lab_*.py`, `docs/experiments/l*.md`, `execution/paper_lab_ledger.py`,
  `cache/cache_store.py::get_history_incremental` (group E, #1578),
  `scripts/train_lgbm.py`, `scripts/train_meta_labelers.py`, `ml/forecast_backfill*.py`.

## Steps

1. br011: `launch_orchestrator` refuses a 409 with no verifiable run id; update the
   pinned test; add an unreadable-latest case.
2. br003: `bootstrap_meta_registry` tracks `uncertain` ids (registry read error,
   `load_latest`/`register` exception) and keeps them; tests for both read errors.
3. br001: `_edgar_filing_stamp` takes max(ET reading, UTC reading); parametrized test.
4. br012: finiteness first in `pbo_basis`/`pbo_basis_of`/`format_pbo`, harness
   summary + both reports, templates, preflight, refresh table, MCP text; webapp
   `isSingleTrialPbo(basis, value)` and `fmtPbo`; a null-PBO Strategy Health mock
   card; vitest + Playwright mock-mode check.
5. br007-br010: scoreboard control label, summary breakdown, queue-state mapping,
   interpolated target.
6. br013: `@cached` negative TTL for empty answers, None never cached.
7. br014: `asyncio.to_thread` for credibility.
8. br019: one batch read + one filter per cycle in the excursion pre-compute.
9. br017: re-run `_baseline_reason` on the fresh view in `_apply`.
10. br018: Σα capped at 1; test, mock note, UI label, docs.
11. br002, br004, br005, br006, br016 as the findings describe.

## Documentation

- `docs/known_issues/batch_review_13_fixes_2026_11.md` + README row.
- `docs/known_issues/audit_group_d_ledger_integrity_2026_11.md` (superseded note).
- `docs/architecture/{webapp-and-gui,validation-and-signals,ml-and-reports,observability-and-apis,testing}.md`.
- `docs/RUNBOOK.md` (br016).

## Verification

Targeted tests of every changed module and its importers, each fix shown to fail
on the old code (checkout of the old file or a mutation), webapp typecheck +
vitest + a mock-mode browser check of Strategy Health, then
`scripts/local_ci.py --profile quick`.
