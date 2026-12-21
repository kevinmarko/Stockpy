# lab_grades_coverage implementation plan (2026-12-21)
Research-only coverage check for FMP `/grades` (wave-3 idea #1). Operator approved the build 2026-12-21.
- `data/fmp_client.py::grades` (one `_fmp_get("grades")` wrapper, job-aware).
- `scripts/lab_grades_coverage.py`: universe from `lab_candidates.txt`, one admitted job, gzip snapshot under `LOCAL_DATA_ROOT/lab_caches/grades`, same-day reuse, per-year report, `--diff` back-fill test, `--limit`, `--dry-run`, `--json`.
- Tests `tests/test_lab_grades_coverage.py` (network mocked). Docs: `docs/FMP_INTEGRATION.md` s30, `docs/architecture/testing.md`, the wave-3 shortlist.
- Out of scope: any study, registry entry, return, signal, setting or order.
