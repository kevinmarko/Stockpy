# pip-audit exceptions: implementation plan (approved by the operator, 2026-12-24)

**Problem.** `pip-audit` fails on `lightgbm` 4.7.0 (CVE-2026-92786) and `pillow` 13.0.0
(CVE-2026-137940). Neither has a fixed release, so the nightly run would stay red, and a red nightly
run blocks further runtime PRs. `--ignore-vuln` would keep hiding them after a fix ships.

**Design.** `scripts/pip_audit_gate.py` runs the pinned `pip-audit` with JSON output. A finding passes
only if it is listed for that package, no fixed version is reported, and the entry's review date has
not passed. Everything else fails, including unusable output. Allowed findings are always printed.

**Documentation.** `docs/RUNBOOK.md` 5.1b, `docs/architecture/testing.md`, `CLAUDE.md`/`AGENTS.md`
(a new exception needs the operator's approval).
