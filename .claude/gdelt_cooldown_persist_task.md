# GDELT cooldown persistence: task tracker

- [x] Root cause from code (in-memory-only state, shared lock held across the spacing sleep, no
      re-check after the slot)
- [x] Failing tests first (28 of 30 fail on origin/main sources)
- [x] Persisted, escalating, fail-open breaker state
- [x] Skipped request costs ~0 s; probe is one request
- [x] conftest isolation + process-global cache classification
- [x] Docs: known issue, README row, data-layer.md
- [x] Targeted tests
- [x] `scripts/local_ci.py --profile quick`
- [ ] Operator: PR, merge, deploy-and-verify, then re-add `gdelt` to SENTIMENT_SOURCES once GDELT answers
