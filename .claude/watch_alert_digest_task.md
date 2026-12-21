# Watch alert digest: task tracker

- [x] digest_watch_alerts + WATCH_ALERT_DIGEST_THRESHOLD (default 5)
- [x] Wired into run_watch_engine before dispatch; no LLM call for a digest
- [x] Tests: test_watch_alert_digest.py (10); existing watch tests (144) green
- [x] Docs: HOW_TO_GUIDE, testing.md, known-issues follow-up
- [x] Mapped and settings tests (438 passed) + the quick gate green (ML steps skipped: no watched path)
- [ ] PR, merge, pull live (needs a restart to take effect: operator OK)
