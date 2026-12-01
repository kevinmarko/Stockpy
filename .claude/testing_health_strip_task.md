# Testing health strip — task tracker (PR 1)

- [x] Read the real formats: `scripts/nightly_local_ci.sh`, `scripts/local_ci.py::print_summary`,
      batch review 13 doc, `scripts/lab_scheduler.py::Event`, `scripts/lab_sleeve_build.py` event kinds
- [x] `scripts/lab_scheduler.py`: `LAST_PASS_FILE`, `write_last_pass`, record in `main`
- [x] `pilots/testing_health.py` + allowlist entry
- [x] `GET /system/testing-health` in `api/pilots_api.py`
- [x] Python tests (helper, route, scheduler record, wrapper-fed parser); new tests shown failing
      without the change (scheduler record on the old scheduler; redaction on a mutant that copies
      every detail)
- [x] `types.ts`, `client.ts`, `mock.ts` (healthy / degraded / deferred / empty)
- [x] `TestingHealthStrip.tsx` + CSS, mounted on Experiments and Today
- [x] vitest: strip, Experiments, Dashboard, mock
- [x] Docs and help text
- [x] Browser check (mock, 390 / 1280, four variants, no console errors, no horizontal overflow)
- [x] `local_ci.py --profile quick`
- [ ] Merge after the held lab PRs #1575, #1568, #1567 (this PR edits `scripts/lab_scheduler.py`)
