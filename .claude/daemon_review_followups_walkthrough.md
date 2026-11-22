# Daemon review follow-ups — walkthrough

## sf_garch_lstm TensorFlow import
- Reproduced: in a process that has imported pandas, `import cnn_lstm_worker` leaves
  `tensorflow` in `sys.modules` (the worker module imports TF at its top).
- `cnn_lstm_process_pool.run_in_subprocess` sent only `func.__name__` anyway; it now
  also takes the name as a string. `sf_garch_lstm` passes `_LSTM_WORKER_FUNC`.
- `test_sf_garch_lstm_does_not_import_tensorflow_in_the_caller` fits and predicts in a
  fresh interpreter with the pool patched and asserts neither `cnn_lstm_worker` nor
  `tensorflow` is imported; another test checks the name is in `_DISPATCHABLE`.

## shutdown vs. the final run-history write
- `_run_one_cycle` increments `_pending_history_writes` in the same locked block that
  clears `_current_run_id`, and decrements it in a `finally` after `record_run`.
- `shutdown()` polls it after the in-flight-run wait, within the same deadline, and
  logs a WARNING if the budget runs out.
- Tests: a slow store makes shutdown wait for the write; a stuck store makes shutdown
  return within its budget and log the warning.

## Flakes fixed on the way
- `test_deleted_interval_key_reverts_through_set_interval`: setting the interval wakes
  the timer thread, whose own `maybe_refresh_settings()` could claim the new store stat
  first, so the test's call returned before the revert landed (captured log showed the
  revert happening after the assertion). The test now sets
  `RUNTIME_FLAGS_REFRESH_ENABLED=False` so only the test refreshes.
- `test_split_readjusted_bars_counted_as_scale_mismatch_and_left_pending`: hashed the
  SQLite file without the file's existing `_settle()` WAL checkpoint.

## Verification
`make local-ci` (PYTEST_XDIST_AUTO_NUM_WORKERS=3): all 11 steps PASS (offline 16473 passed).
