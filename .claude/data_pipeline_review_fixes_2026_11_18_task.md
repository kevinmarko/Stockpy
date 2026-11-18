# Task tracker — data-pipeline review fixes (2026-11-18)

Plan: `.claude/data_pipeline_review_fixes_2026_11_18_implementation_plan.md`.
Walkthrough: `.claude/data_pipeline_review_fixes_2026_11_18_walkthrough.md`.

## Agents (one git worktree each, file-disjoint)
- [ ] Agent 1 (Opus) — FRED/macro: findings 1, 2, 7, 8 (`data_engine.py` macro region, `macro_engine.py`)
- [ ] Agent 2 (Opus) — bar store: findings 3, 5, 6, 9, 10, 12 (`data/historical_store.py`, `data/market_data.py`, repair script, settings description)
- [ ] Agent 3 (Sonnet) — FMP key redaction + `/data/macro`: findings 4, 11 (`data/fmp_client.py`, `api/data_api.py`)
- [ ] Agent 4 (Sonnet) — fundamentals fetch: findings 13, 14, 10-fallback (`data_engine.py` fetch region, `conftest.py`)
- [ ] Agent 5 (Sonnet) — pipeline wiring: findings 15, 5-consumer, 13-funnel (`main_orchestrator.py`, `pipeline/*`, `investyo_mcp_server.py`)

## Parent
- [x] `.anchor/` added to `.gitignore`
- [x] Plan copied to `.claude/`
- [ ] Merge the 5 branches; swap Agent 5's literal for `STALE_BARS_ATTR`
- [ ] Re-run the scratch reproductions against the merged code
- [ ] Docs: `docs/architecture/data-layer.md`, `docs/architecture/signal-engines.md`, two new `docs/known_issues/*_2026_11.md` + README rows, RUNBOOK note
- [ ] Walkthrough
- [ ] `python scripts/local_ci.py --profile pr` green on the merged head
- [ ] Push, draft PR, subscribe; mark ready and squash-merge; fast-forward local main
