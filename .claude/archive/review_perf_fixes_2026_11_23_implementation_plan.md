# Review perf + bug fixes (2026-11-23) — implementation plan

Goal: apply the nine findings of the 2026-11-23 high-effort review (operator asked for "minimal
edits") without changing any real-money or live-execution behavior.

Approach, one minimal change per finding (details in
`.claude/review_perf_fixes_2026_11_23_walkthrough.md`):
1. Correct the FMP grades path. 2. Don't count today's session before 09:30 ET.
3. Clamp FMP news `from`; bound GDELT to its searchable window. 4. JSON disk copy of positive
fundamentals. 5. Thread-pool the ingestion loop, with locks for FinBERT and shared counters.
6. Background FinBERT preload; local-snapshot load. 7. 429 opens the Wikimedia cooldown.
8. Memoize schema setup and engines per DB. 9. Warn once about unknown sentiment sources.

Risks handled: FinBERT is not thread-safe (lock); disk cache leaking between tests (per-test
conftest redirect); schema memo hiding a replaced DB (`reset_schema_ensure_cache`, not memoizing
in-memory DBs, failed attempts not remembered).

Docs: `docs/known_issues/daemon_strategy_step_network_bottleneck_2026_11.md` (follow-up section),
`docs/FMP_INTEGRATION.md`, `docs/architecture/data-layer.md`.

Verification: targeted tests per module, then the offline suite (`make ci` equivalent) and lint.
