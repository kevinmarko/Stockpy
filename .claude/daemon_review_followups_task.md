# Daemon review follow-ups — task tracker

- [x] Reproduce: `import pandas; import cnn_lstm_worker` loads tensorflow
- [x] sf_garch_lstm dispatches by name; run_in_subprocess accepts a name
- [x] shutdown() waits for in-flight run-history writes (bounded)
- [x] Tests: tests/test_tensorflow_lazy_import.py (3), tests/test_daemon_runtime.py (2)
- [x] Fix two flakes local-ci surfaced (timer refresh race; missing WAL _settle)
- [x] make local-ci: all steps PASS
