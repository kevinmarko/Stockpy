# Implementation plan: scope the fake `tensorflow` in the CNN-LSTM tests

Follow-up to #1301 (`docs/known_issues/local_ci_red_on_main_test_clock_and_tf_stub_2026_11.md` §2).
Tier: test-only, so low-risk. It is shipped as a PR because the operator asked for one.

## Problem
`tests/test_cnn_lstm_worker.py`, `tests/test_lstm_attention_worker.py` and
`tests/test_forecasting_lookahead.py` write fake `tensorflow*` modules into `sys.modules`,
and bind their mocks onto `cnn_lstm_worker` / `forecasting_engine`, at module level.
Collection runs that code in every worker before any test, and nothing undoes it. As a
result, every later test sees:
- `importlib.util.find_spec("tensorflow")` reporting TensorFlow as installed;
- `TENSORFLOW_AVAILABLE` as `True` on both modules, with `MagicMock` layer names.

## Steps
1. `tests/_tensorflow_stub.py`: add `scoped_tensorflow_stub(stubs, target, bindings)`, a
   `MonkeyPatch.context()` that runs `setitem(sys.modules, ...)` and
   `setattr(..., raising=False)` and undoes both.
2. In each of the three modules:
   - import the engine module as-is (honest import-time state);
   - list `_TF_STUBS` and the bindings;
   - apply them from a `scope="module", autouse=True` fixture;
   - drop the collection-time and per-test re-binds.
3. `tests/test_tensorflow_stub_scoping.py`:
   - import the three modules and assert that no stub or mock is left, that `find_spec`
     agrees with `PathFinder`, and that both flags are `False` without TensorFlow;
   - add an AST guard against `sys.modules` writes in code that runs at import.
3b. Fix any test that depended on the leak. Found: `TestCnnLstmCacheConventionStamp` in
    `tests/test_forecast_model_persistence.py`, whose `cache` fixture now stubs
    `tensorflow.keras.callbacks` itself.
4. Verification:
   - the three files alone, together and in reverse order;
   - mutation-check each new test;
   - `scripts/local_ci.py --profile pr`.
5. Documentation:
   - new `docs/known_issues/tensorflow_test_stub_leak_2026_11.md` plus a README row;
   - update the follow-up note in the #1301 doc;
   - update the stub bullet in `docs/known_issues/pytorch_lightgbm_libomp_collision.md`;
   - add a `docs/architecture/testing.md` entry;
   - add one sentence to the test-isolation rule in `CLAUDE.md`/`AGENTS.md`.

## Not changed
- Product code.
- The `PathFinder` skip condition in `tests/test_tensorflow_lazy_import.py`, which is
  still the right question for a child interpreter.
- The defensive `monkeypatch.setattr(forecasting_engine, "TENSORFLOW_AVAILABLE", ...)`
  calls in other tests, which are per-test and harmless.
