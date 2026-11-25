# Rule Tests screen — implementation plan (2026-11-25)

Operator picked wireframe option 2 (master–detail study lab) plus option 3's control room
(wireframes: https://claude.ai/artifact/WcYWTfG7WknPNzSMwS9EYw).

## Scope
1. Backend reads (`pilots/rule_study_lab.py`, dependency-light):
   - `GET /strategy/rule-studies/{study_id}/detail` — arms, entries, amendments. Entries carry only
     open/closed/lost counts before the frozen read (no per-arm outcome: no peeking).
   - `GET /strategy/rule-studies/promotions` — adoption audit, auto-adopt flag, cumulative bound.
2. Backend command: `POST /strategy/rule-studies/promotions/{id}/rollback` (command token +
   `GENERAL_SETTINGS_WRITES_ENABLED`, dry run by default) over `rule_study_promotion.rollback`.
3. Webapp: `screens/RuleTests.tsx` as the Strategies tab `/strategies/rule-tests`; reuse
   `RuleStudiesPanel` helpers and `EntryDecisionPanel` (S1). Auto-adopt toggle reuses
   `PUT /settings/feature-flags` with the typed confirmation (`DANGEROUS_KEYS`).
4. Tests: `tests/test_pilots_rule_study_lab.py`, `webapp/src/screens/RuleTests.test.tsx`, pinned
   tab lists updated.
5. Docs: `docs/architecture/observability-and-apis.md`, `webapp-and-gui.md`, `testing.md`,
   `docs/HOW_TO_GUIDE.md` §24. No CLAUDE.md rule changes.

## Not in scope
- Running `scripts/rule_study_report.py` from the screen (copy-only command; the daily launchd job
  freezes reads). No setting defaults change.
