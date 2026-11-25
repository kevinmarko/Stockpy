# Insider-feed stamp + sector-correlation write gate: implementation plan (2026-11-25)

Backlog B4 + B6 (`.claude/improvement_backlog_2026_11.md`); pipeline sweep P5 + P7
(`.claude/bug_sweep_pipeline_2026_11_findings.md`). Plan approved by the coordinating session's brief
(no plan mode: unattended worker). Branch `insider-stamp-and-sector-write-gate`.

## P5 / B4: stamp the insider feed only on a real answer
- `data/fmp_feeds_market.py::fetch_insider_stats`: add `strict: bool = False`. Strict returns `None` on
  failure (FMPUnavailable incl. skipped/404/429, wrong payload type, all-unusable items, any exception, empty
  symbol), `[]` on an answered-empty payload. Mirrors `fetch_earnings_rows(strict=True)`. Default unchanged.
- `pipeline/production_steps.py::_apply_fmp_insider`: call with `strict=True`; `mark_insider_fetched` only on
  `[]`; on `None` log INFO and stamp nothing (archive still read back; retried next cycle).
- Trade-off vs #1406: an answered-empty symbol is still stamped, so it is not refetched every cycle.

## P7 / B6: write-time gate on `record_correlations`
- `sector_selection_engine.run_sector_selection(..., may_persist=None)`: call before each
  `record_correlations`; falsy/raising → skip that write.
- `_apply_sector_selection(dashboard_df, may_persist=None)`: early return when the gate is closed; pass it on.
- `StrategyEvalStep`: `may_persist=lambda: should_persist(ctx)`.

## Tests
- New `tests/test_production_steps_insider_failure_stamp.py`; new class
  `TestWriteTimePersistGate` in `tests/test_production_steps_sector_selection.py`; update one assertion in
  `tests/test_fmp_feeds_market.py`. Run before (origin/main sources) and after.

## Docs
- `docs/known_issues/insider_feed_stamp_on_failed_fetch_2026_11.md`,
  `docs/known_issues/sector_selection_write_ignores_abandon_2026_11.md`, two README rows.
- `docs/FMP_INTEGRATION.md` (`FMP_INSIDER_REFRESH_DAYS` row), the #1406 write-up's "Related, not fixed"
  note, findings P5/P7 rows and backlog B4/B6 marked done. CLAUDE.md: no rule changed, untouched.

## Out of scope
No real-money path, no setting default, no dependency change.
