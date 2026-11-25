# Task tracker: webapp session labels + S3 rules UI

- [x] Find what changed on 2026-11-25 (PR-1 inert; S3 re-base uncommitted elsewhere)
- [x] `classify_paper_session` + tests (`tests/test_shared_market_hours_session_labels.py`)
- [x] Session fields on paper orders / closed trades / position detail + tests
- [x] `entry_rules_check` on entry-study cards + tests (registry-independent)
- [x] Arm "back on" wording + test
- [x] Webapp: SessionBadge, Paper Broker + PositionWorkbench columns, Rule Tests, Trade-quality note
- [x] Mock fixtures incl. honesty cases (null session, unreadable live rule, differing sector cap)
- [x] Webapp tests, typecheck, browser check (mock + local live API on a temp DB)
- [x] Docs + help text
- [ ] `make local-ci`
- [ ] PR (after the operator's go-ahead)
- [x] Trimmed by #1381 (operator, 2026-11-25): session labels and control text removed, `entry_rules_check` kept (see the walkthrough)
