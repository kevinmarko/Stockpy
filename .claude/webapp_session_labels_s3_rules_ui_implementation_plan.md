# Webapp: session labels, S3 arm descriptions, live entry rules (implementation plan)

> **Trimmed (2026-11-25, #1381):** the session labels (`classify_paper_session`, `annotate_*_sessions`, `SessionBadge`) and the S3 control text (`entryRulesSummary`, "back on (control off)") described below were removed. Only `entry_rules_check` remains. See "Trimmed by #1381" at the end of the walkthrough.

Thread: "Show today's trading changes in the webapp" (2026-11-25).

## Goal
Make the Pilots PWA show the trading changes of 2026-11-25:
1. Label each paper order and trade as pre-market, regular, after-hours (or market closed).
2. Show the S3 rule-study arms with arm A described from its own rules (the "no caps" control
   once the re-base, amendment 8, lands) and each other arm by the rule it puts back.
3. Show the live sector cap (and every other entry rule S3 pins) next to arm A's value.

Respect the S3 no-peeking rule: settings and counts only, never per-arm returns.

## State found
- On `main`, S3 arm A still has a sector cap of 2 and the sector-cap default is 2. The re-base is
  uncommitted work in another session's worktree (`s3-no-caps-control`). This change does not
  touch it: everything is read from the registry and live settings, so the UI follows it once it
  merges.
- Extended-hours PR-1 (#1365) added `shared/market_hours.paper_session` but wired no caller, and
  `OrderIntent.session` is not persisted. So labels are derived from each row's own timestamp.

## Changes
- `shared/market_hours.py::classify_paper_session(ts)`: pre / regular / post / closed / None, no
  network (`offline_us_market_open` + `paper_session` for half days); None when unknown.
- `pilots/paper_broker.py`: `session` on orders, `entry_session` / `exit_session` on closed trades
  (also the position-detail lists in `pilots/paper_portfolio.py`).
- `pilots/rule_studies.py`: `entry_rules_check` on entry-study cards (live vs control per rule).
- `pilots/rule_study_lab.py`: "sector cap 2 back on (control off)" wording when the control has
  the rule off.
- Webapp: `SessionBadge`, Session columns (Paper Broker orders / closed trades / position detail),
  `ruleStudyRules.ts`, Rule Tests arm table + Live control settings card, Trade-quality controls
  note under each entry rule S3 pins.

## Docs
`docs/architecture/observability-and-apis.md`, `docs/architecture/webapp-and-gui.md`,
`docs/architecture/testing.md`, `webapp/src/help/helpContent.ts` (Paper Broker help).

## Defaults
No setting defaults change. No paper or live trading behavior changes (read paths only).
