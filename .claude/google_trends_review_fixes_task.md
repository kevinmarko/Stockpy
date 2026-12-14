# Google Trends review fixes — task tracker

Plan: `.claude/google_trends_review_fixes_implementation_plan.md`. Five agents, one branch
(`claude/google-trends-svi-live-drw74r`), integrated by the lead.

- [x] A (daemon, `desktop/daemon_runtime.py`, `data/trends_store.py`): findings 1, 2, 10; daemon side of 4, 5, 7, 11
- [x] B (client, `data/google_trends_client.py`): findings 4, 6, 7, 11
- [x] C (view/store): findings 3, 9, 12
- [x] D (stitcher, bulk read, ASVI tail): findings 5, 8
- [x] E (defaults, docs): findings 13, 14
- [x] Integration: cherry-picks, no conflicts; 597 Trends/daemon tests pass
- [x] Docs: known-issue addendum, `docs/architecture/testing.md`, signal doc, HOW_TO_GUIDE
- [ ] `make local-ci ARGS="--profile quick"`
- [ ] PR, merge, deploy to the Mac and restart the daemon
