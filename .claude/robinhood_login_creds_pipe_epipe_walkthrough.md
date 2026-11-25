# Walkthrough: Robinhood login survives a worker that exits before reading its credentials (2026-11-25)

## Symptom

A clean-`main` `make local-ci` offline run (2026-11-25) failed
`tests/test_robinhood_login.py::TestSingleFlight::test_new_job_starts_once_the_previous_one_is_terminal`:

```
data/robinhood_login.py:497: in start_login
    _launch(job, username=username, password=password)
data/robinhood_login.py:544: in _launch
    with os.fdopen(creds_w, "w", encoding="utf-8") as fh:
E   BrokenPipeError: [Errno 32] Broken pipe
```

It passes alone and in most runs.

## Root cause

`_launch` starts the worker with `Popen` and only then writes the one credentials line into the
`--creds-fd` pipe. The test stub's `success` mode never reads that pipe: it emits its events and
exits. When the parent is descheduled between `Popen` and the write (a loaded xdist run), the
child has already exited, the pipe has no reader, and the write raises `EPIPE`. `start_login`
re-raised it.

The same thing can happen in production: the real worker reads the line first, but a worker that
dies at startup (import error, killed by the OS) leaves the parent with the same closed pipe. The
caller then got a raw `BrokenPipeError` instead of a job that reports the failure, against
CONSTRAINT #6 (degrade, never crash the caller).

## Fix

`data/robinhood_login.py::_launch` catches `BrokenPipeError` around the credentials write, logs a
WARNING and carries on: the job is registered and both background threads start as usual. The
child's own events decide the outcome. A child that emitted a result before exiting ends in that
state. A child that emitted nothing is failed by the deadline thread with `child_start_failed`,
which also releases the cross-process lock. The fd is closed either way, because the file object
closes it even when the flush fails.

## Tests

- `tests/fixtures/robinhood_login_worker_stub.py`: a new `exit_silently` behavior, which exits
  at once without reading credentials or writing events.
- `tests/test_robinhood_login.py::TestWorkerExitsBeforeReadingCredentials`: a Popen wrapper waits
  for the child to exit before `_launch` writes, which makes the race deterministic.
  - `success` in `refresh` and in `connect` mode ends `succeeded` and does not raise.
  - `exit_silently` ends `failed` / `child_start_failed`, and a new login can start afterwards.
  - All three fail on the old `_launch` with `BrokenPipeError` and pass with the fix.

## Not changed

No setting or default changed. No login path, single-flight rule or deadline changed.
