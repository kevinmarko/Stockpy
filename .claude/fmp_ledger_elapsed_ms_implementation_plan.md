# FMP ledger `elapsed_ms`: implementation plan

Goal (operator, 2026-12-07): measure each FMP request's HTTP round trip so the
two-worker quote pass question (#1665 saved ~9 s, not ~16 s) can be settled by
measurement instead of inference.

1. `data/fmp_usage.py`: `elapsed_ms REAL` in the `requests` schema; the column
   migration takes `(name, type)` pairs (`_ADDED_COLUMNS`) so it is added as
   REAL in place (`ALTER TABLE ADD COLUMN`, no rewrite); `record(elapsed_ms=)`
   stores a finite non-negative value rounded to 0.1 ms, else NULL.
2. `data/fmp_client.py::_fmp_get`: stopwatch around `_http_get` only (after the
   throttle), passed to both ledger writes (response and transport error).
   `_perf_counter` is bound at import so fake throttle clocks in tests never
   drive it.
3. `.claude/skills/fmp-usage-measure/scripts/cycle_usage.py`: per-endpoint
   p50/p90/max; "not measured" when no row has the column value.
4. Tests: new `TestElapsedMs` (fail on main), `tests/test_fmp_usage_measure_latency.py`.
5. Docs: `docs/FMP_INTEGRATION.md` (ledger section), the skill's SKILL.md.
   CLAUDE.md unchanged (no rule or command changed).
6. Gate: targeted + `local_ci --profile quick`; deploy (daemon restart migrates
   the live ledger on its first connection).

Defaults changed: none. FMP traffic: unchanged (no new request).
