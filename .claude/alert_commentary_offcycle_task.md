# Alert commentary off the cycle: task tracker

- [x] A. Alert-only model setting, router passes it for the alert job only
- [x] B. Cache-key variant (model | rule | detail | template)
- [x] C. Background dispatcher, submit/flush/drain/reset, run_watch_engine submit, daemon teardown flush
- [x] Settings: model, background, max concurrency, batch deadline (ALLOWED_KEYS, .env.example)
- [x] Dispatcher registered in tests/_process_global_caches.py and stopped from the root conftest
- [x] tests/test_watch_alert_background_dispatch.py (22 tests)
- [x] Docs: HOW_TO_GUIDE section 14, docs/architecture.md, docs/architecture/testing.md, known issue + README row
- [x] Targeted tests green (see PR body for counts)
- [ ] Lead: `make local-ci ARGS="--profile quick"`, review, push, PR
