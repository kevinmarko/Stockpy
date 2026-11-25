# Pilots API paper reads: shared read-only engine: task tracker

- [x] Shared engine keyed by DB URL, with a reset hook (RESETTABLE + conftest dispose)
- [x] Paper-broker reads switched; per-request dispose removed
- [x] Tests, docs, regenerated settings census/liveness
- [x] Two independent reviews (correctness/isolation, concurrency/resources): no defects
- [x] Full make local-ci (touches conftest.py and tests/_process_global_caches.py)
- [x] PR, squash-merge, sync main, message lead
