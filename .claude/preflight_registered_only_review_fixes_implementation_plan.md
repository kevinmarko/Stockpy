# Preflight registered-only review fixes: implementation plan

Follow-up to #1162 (`ea0b9b49`), which added `registered_only` to
`scripts/preflight_check.py::check_validation_reports` and documented the 2026-11-15 validation refresh.
A code review of #1162 found 11 issues, one of them a fail-open hole in a safety gate. This plan fixes all
of them with minimal edits.

**Scope tier.** `scripts/preflight_check.py` is gate logic, so this goes through a branch and a PR (CLAUDE.md
branch workflow, "Everything else"). **Feature freeze.** This is a bug fix and a docs/test change, which the
freeze allows. No new settings, signals, strategies or screens. No gate threshold changes.

## Gate logic (`scripts/preflight_check.py::check_validation_reports`)
1. **Fail-open on an empty registry.** An empty or unimportable `STRATEGY_REGISTRY` made the gate PASS,
   because nothing was registered and nothing was missing. It now FAILs with
   `strategy registry unavailable (<reason>); judged every summary file instead`, logs at WARNING, and
   judges every summary file. A gate that cannot find its allowlist must not pass.
2. **PASS message accuracy.** The PASS text counted archived files that were skipped ("All 53 ..."). It now
   reports the judged registered reports and the ignored unregistered files separately.
3. **Corrupt-file handling.** An unreadable archived summary still failed the gate, and an unreadable
   registered one was reported twice (once as "could not parse", once as "no validation report"). Unreadable
   files whose file-name id is not registered are now skipped; registered ones are reported once, as
   "could not parse".
4. **`strategy_id` fallback.** A summary with no `strategy_id` fell back to `f.stem`
   (`x_validation_summary`), which never matches a registry key. It now falls back to the file name minus
   `_validation_summary.json`. A JSON document that is not an object is a parse failure.
5. **Silent fallback.** The registry-import fallback logged at DEBUG. It is now WARNING plus the visible
   problem from item 1.
9. **Default.** `registered_only` defaulted to False although every production caller (`run_checks`,
   `--validation-staleness-only`) passed True. The default is now True. `registered_only=False` keeps the
   all-files behavior.

## Tests (`tests/test_preflight.py`)
7. Assert that `run_checks` passes `registered_only=True`; cover the empty-registry and unimportable-registry
   FAIL paths, and add a case for each other changed behavior above (PASS-message split, corrupt archived vs
   corrupt registered files, `strategy_id` fallback, non-dict JSON, new default).
   `TestValidationReportsRegisteredOnly` is the home for these. Existing tests that rely on the all-files
   behavior pass `registered_only=False` explicitly.

## Documentation
6. `docs/HOW_TO_GUIDE.md` (preflight table row and the harness paragraph), `docs/RUNBOOK.md` (§3.4 and the
   cron section) and `deploy/crontab.txt` described "at least one report" and the `main_pipeline` remedy.
   Rewrite them for registered-only semantics, with `python -m scripts.refresh_validations --strategies <name>`
   as the remedy.
8. `docs/VALIDATION_STRATEGY_FIX_LOG.md` and `docs/signals/{cross_sectional_momentum,graham_value,macd_momentum}.md`:
   the 2026-11-15 re-run tables used inferred bounds for 2026-09-26 although measured values exist in
   `reports/history/*_validation_history.jsonl`. Replace them with the measured values
   (`cross_sectional_momentum` PBO 0.356 -> 0.867, `macd_trend` DSR 0.9519 -> 0.9493,
   `deep_value_edgar_pit` Sharpe 0.528 -> 0.494).
10. Move each re-run write-up inside its signal doc's "Backtest Validation" section as a `###` subsection;
    #1162 appended them after it.
11. This plan, the task tracker and the walkthrough (`.claude/preflight_registered_only_review_fixes_*.md`).
    #1162 shipped none.

**Documentation-update step (required by CLAUDE.md).** Touched: `docs/HOW_TO_GUIDE.md`, `docs/RUNBOOK.md`,
`deploy/crontab.txt`, `docs/VALIDATION_STRATEGY_FIX_LOG.md`, the three `docs/signals/*.md` pages, and the
`check_validation_reports` docstring. Not touched, with the reason: `CLAUDE.md`/`AGENTS.md` (no rule,
command or top-level fact changed; they stay exact mirrors), `docs/architecture/*.md` (the check's
internals are not described there) and `docs/known_issues/` (no production incident).

## Design decisions
- **Allowlist, not a denylist.** `pilots/validation_trend.py` hides archived strategies with a denylist
  (`ARCHIVED_STRATEGY_IDS` / `ARCHIVED_STRATEGY_PREFIXES`). A gate must do the opposite: it must fail closed
  for any registered strategy, and it must drop a strategy automatically once that strategy leaves
  `STRATEGY_REGISTRY`. An allowlist gives both; a denylist needs a manual edit for every removal and
  silently judges (or silently skips) anything it has not heard of. The two answer different questions: the
  Pilots view intentionally keeps showing non-archived orphans, so the operator sees them; the gate judges
  only what the refresh script still validates.
- **Read the registry by import, not by AST parsing.** The import costs about 0.3 s (measured), and it
  judges the registry `scripts/refresh_validations.py` actually runs, including anything built
  programmatically. Parsing the source would be faster but could disagree with the real registry.
- **Fail closed on an unavailable registry.** Judging every file is the conservative fallback, and the
  FAIL entry makes the degraded state visible instead of hiding it in a log.

## Verification
Targeted: `tests/test_preflight.py` and `tests/test_bug_hunter.py`. Then `make ci`, then `make local-ci`
(its table goes in the PR; there is no remote CI). Results are recorded in the walkthrough, not here.
