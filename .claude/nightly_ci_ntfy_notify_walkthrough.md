# Nightly CI ntfy push: walkthrough (2026-12-20)

**Why.** The operator asked for it (2026-12-20). The nightly wrote only `last_status`, so a red or
deferred night went unseen until someone checked by hand; Saturday's red run was found a day late.

**What.**
- New `scripts/nightly_ci_notify.py`. It reads the run log and sends one `alerting.notify` push:
  - green: low priority, the head commit and the pass count;
  - red: high priority, the failing local_ci steps and up to 5 failing tests, then "+N more";
  - deferred: default priority, with the precheck's reason.
- Anything it cannot read is reported as unavailable, never guessed. It always exits 0.
- `scripts/nightly_local_ci.sh` records the result before a deferred exit code is reset to 0, then
  calls the notifier with `|| true`. That only happens when the script exists and `.venv` is present.
  `NIGHTLY_CI_NOTIFY=0` turns it off.

**Proof.**
- `tests/test_nightly_ci_notify.py`: 12 tests.
- `tests/test_nightly_local_ci_schedule.py`: 5 new wrapper cases (green/red pass-through, deferred is
  not red, a failing notifier keeps the exit code, off switch).
- Rendered against the two real recent logs (12-18 deferred, 12-19 red), both correct.
- Testing-health tests still parse the log.

**Docs.** `docs/RUNBOOK.md` §5.1b ("Phone push") and `docs/architecture/testing.md`.

**Deploy.** None needed beyond a pull: the plist runs the wrapper from the checkout, and the daemon
does not import either file.
