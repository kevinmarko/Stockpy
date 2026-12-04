# EDGAR sentiment deadline: implementation plan

Problem: at 09:09 ET the 4 h EDGAR submissions cache had expired for ~65 symbols; serialized SEC
re-downloads used the whole 60 s `SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE` and every later symbol lost
all sources. `EdgarSource.fetch` never checked the deadline.

Plan
1. `EdgarSource`: on a submissions cache miss, skip the download (before `_throttle`) when
   `deadline_exceeded()` or `download_deadline` has passed; return `[]`; cache hits always served.
2. `SentimentSource.download_deadline` set by the composite for `edgar` to
   `cycle start + SENTIMENT_EDGAR_DOWNLOAD_BUDGET_SHARE * budget`; new setting (float, 0.5, `0<x<=1`).
3. Per-cycle counters (EDGAR hits/misses/downloads/skipped; per-source attempted/docs; deadline-skipped
   symbols) and one INFO summary line from `CompositeSentimentSource.log_cycle_summary`, called once by
   `_run_multi_source_ingestion` after the symbol loop.
4. Tests: `tests/test_edgar_sentiment_deadline_2026_12.py`, run against origin/main first.

Documentation update step: `docs/known_issues/edgar_sentiment_budget_starvation_2026_12.md` + README row,
`docs/architecture/testing.md` row, `docs/architecture/data-layer.md` sentiment entry. CLAUDE.md /
AGENTS.md unchanged (no rule, command or top-level fact changed).

Tier: runtime code (signals/data ingestion, paper-only impact): targeted tests + `local_ci` quick profile.
Defaults changed: new `SENTIMENT_EDGAR_DOWNLOAD_BUDGET_SHARE=0.5` ships on.
