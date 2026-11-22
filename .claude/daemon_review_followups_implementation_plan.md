# Daemon review follow-ups — implementation plan

Two items left open by #1281 (daemon review round 2):

1. `ml/models/sf_garch_lstm.py` imported `cnn_lstm_worker` in the calling process
   (the metrics API, after pandas) only to pass a function to `run_in_subprocess`.
   That import loads TensorFlow there (Abseil deadlock order). Fix: pass the
   worker function's name as a string; `run_in_subprocess` accepts a function or a name.
2. `OrchestratorDaemon.shutdown()` could return (then `os._exit`) while a finished
   run's `pipeline_runs` write was still in flight, because the run slot is freed
   before that write. Fix: count pending history writes under the lock that frees
   the slot; `shutdown()` waits for them inside its existing budget.

Docs: `docs/known_issues/cnn_lstm_tf_deadlock.md`, `docs/architecture/webapp-and-gui.md`.
No settings or defaults change.
