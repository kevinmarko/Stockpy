# Task tracker — data-pipeline review fixes (2026-11-18)

Plan: `.claude/data_pipeline_review_fixes_2026_11_18_implementation_plan.md`.
Walkthrough: `.claude/data_pipeline_review_fixes_2026_11_18_walkthrough.md`.

## Agents (one git worktree each, file-disjoint)
- [x] Agent 1 (Opus) — FRED/macro: findings 1, 2, 7, 8 (`data_engine.py` macro region, `macro_engine.py`)
- [x] Agent 2 (Opus) — bar store: findings 3, 5, 6, 9, 10, 12 (`data/historical_store.py`, `data/market_data.py`, repair script, settings description)
- [x] Agent 3 (Sonnet) — FMP key redaction + `/data/macro`: findings 4, 11 (`data/fmp_client.py`, `api/data_api.py`)
- [x] Agent 4 (Sonnet) — fundamentals fetch: findings 13, 14, 10-fallback (`data_engine.py` fetch region, `conftest.py`)
- [x] Agent 5 (Sonnet) — pipeline wiring: findings 15, 5-consumer, 13-funnel (`main_orchestrator.py`, `pipeline/*`, `investyo_mcp_server.py`)

## Parent
- [x] `.anchor/` added to `.gitignore`
- [x] Plan copied to `.claude/`
- [x] Merge the 5 branches; pin Agent 5's literal to `STALE_BARS_ATTR` (test-enforced; kept local because of the lazy import)
- [x] Re-run the scratch reproductions against the merged code
- [x] Docs: `docs/architecture/data-layer.md`, `docs/architecture/signal-engines.md`, two new `docs/known_issues/*_2026_11.md` + README rows, RUNBOOK note
- [x] Walkthrough
- [x] First `local_ci --profile pr` run: offline step red on 2 tests, both fixed (7c4a646):
  stale `completions/investyo.zsh` (regenerated); the live-queue scoring-parity test, which was
  pre-existing on main (same PYTHONHASHSEEDs fail at bad24fb). Its root cause was an
  order-dependent float sum in `signals/multifactor.py::_zscore_winsorize`, now row-order invariant.
- [x] Review round (operator request): three independent reviewers (bar store; FRED/macro +
  fundamentals; pipeline wiring + FMP/API + multifactor). Each reproduced a bug with a failing
  test before fixing it. Fixes in 9535406, 31f1993 and a61b999, each re-checked against the
  pre-fix code; docs updated. See the walkthrough's "Review round" section.
- [x] `python scripts/local_ci.py --profile pr` green on the merged head (3771e8d: offline 14053 passed / 28 skipped, slow 53 passed, coverage 79%, webapp, bandit, pip-audit)
- [x] Push, draft PR, subscribe; mark ready and squash-merge (#1185 → fe48e90); fast-forward local main
- Follow-up: the three open items are closed in `.claude/data_pipeline_open_items_2026_11_18_task.md`
