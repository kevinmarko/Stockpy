# Task: scope the fake `tensorflow` in the CNN-LSTM tests

- [x] Reproduce the leak with a probe that imports the three modules as collection does
      (no TensorFlow installed: `find_spec` True, both flags True, worker layer names MagicMock)
- [x] `tests/_tensorflow_stub.py::scoped_tensorflow_stub`
- [x] `tests/test_cnn_lstm_worker.py`: module-scoped fixture, plain import, per-test re-bind removed
- [x] `tests/test_lstm_attention_worker.py`: same
- [x] `tests/test_forecasting_lookahead.py`: same, with `forecasting_engine` bindings
- [x] Files pass alone (26 / 6 / 33), together (65) and in reverse order (65)
- [x] Found and fixed a hidden dependent: `TestCnnLstmCacheConventionStamp` (6 of 9 failed alone on `main`); its fixture now stubs `tensorflow.keras.callbacks` itself
- [x] `tests/test_tensorflow_stub_scoping.py` (4 leak checks and an AST guard)
- [x] Mutation checks: module-level write back, helper not undoing, module-level bindings back
- [x] The new test against the old modules: 5 failed
- [x] Docs: known issue plus index row, the #1301 doc note, the libomp doc bullet, testing.md, CLAUDE.md/AGENTS.md
- [ ] `scripts/local_ci.py --profile pr` green on the PR head
- [ ] PR opened with the local-ci table
