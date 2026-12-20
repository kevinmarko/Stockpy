# Batch review 30 fixes: implementation plan

The review covered #1718 (re-read), #1719, the direct commit `13a16a66` (L11 phase 1), #1716, #1633 and #1720. It
ran in session with five Sonnet reviewer subagents, $0 spent. Every finding was checked against current main
before being classed. Detail per finding: `docs/known_issues/batch_review_30_fixes_2026_12.md`.

**Fix (all minor):**
- **#1633, lab ledger status:**
  - br001: flag a partial newest marks session.
  - br002: never print 0.0 live equity for a ledger with no account row.
  - br003: label positions valued at cost.
- **#1720, rescale shadow:**
  - br004: skip a refetch that stored no new history.
  - br005: skip the prediction when the refetch allowance is used up.
  - br006: report the every_bar exact share.
  - br007: quote the report URI.
- **#1719, watch alerts:** br008, keep a failed synchronous push for retry. This follows the operator's br004
  decision of 2026-12-18; no new decision is needed.
- **L11:** br010, give a failed EDGAR fetch its own status and mark the STOP verdict provisional. A dated
  study-file note records it; no rule changes.
- **#1716:** br020, the fetch-stats label.

**Leave open:** br015, br016, br019 (L11 book-phase follow-ups), br018, br023, br024 (minor).

**No change needed:** br009, br011-br014, br017, br021, br022.

**Docs:**
- the known-issues doc and its index row;
- the L11 study note;
- `docs/architecture/testing.md`. It is not needed: no new test file, only additions to mapped files.

**Gate:** targeted tests, plus `make local-ci ARGS="--profile quick"`.

**Deploy:**
- **No daemon restart is needed:**
  - `scripts/paper_lab_ledger.py`, the shadow (the nightly jobs) and the L11 pass are run by hand or as jobs.
  - The daemon imports `watch_engine.py`, but `run_watch_engine` uses the synchronous path only without LLM
    commentary.
- br008 needs a daemon restart before it is live in the daemon. Ask the operator.
