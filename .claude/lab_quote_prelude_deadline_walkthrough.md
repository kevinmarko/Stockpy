# Lab quote prelude deadline: walkthrough (2026-12-03)

**Gap:** `LabSleeveStep`'s runner (`execution/lab_sleeves.py::run_lab_sleeves`) bounded only its order loop by
`deadline_s` (0.8 x `PIPELINE_STEP_TIMEOUT_SECONDS`). The ~500-symbol serial quote prelude ran first with no check, so an FMP
outage could consume the 1800 s step timeout and leave nothing ordered or recorded.

**Fix:** the `deadline_s` default moved above the prelude (same expression); the prelude checks `clock() - t0 > deadline_s`
before each quote (not in preview, as the order loop does not defer previews) and stops. The unchanged order loop then
records every order of a planned sleeve `deferred: step deadline` (`report.deferred`). A sleeve with no plan and a name that was
never quoted is not planned (write-once plans must not freeze a degraded book) and gets a `skip`; it is planned whole next hourly
cycle. No quote is fabricated; the runner stays inside its try/except. One WARNING reports counts.

**Unchanged:** methods, targets, fill rules, rates, settings, defaults, order loop. Paper lab ledger only.

**Evidence:** `tests/test_lab_sleeves.py` (4 new tests); fail-before log in the PR description summary.
**Known limit:** a single quote call that hangs is not interrupted (FMP calls carry their own timeouts); only the loop between calls is bounded.
