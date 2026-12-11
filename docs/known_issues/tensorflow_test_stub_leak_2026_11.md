# Fake `tensorflow` from three test modules leaked into every later test (2026-11)

> **Archived context (2026-12).** The CNN-LSTM tests that leaked the fake `tensorflow` and the scoping helper `tests/_tensorflow_stub.py` moved to `legacy/tests/` with the forecaster (CNN-LSTM archive PR B). What stays in `tests/` is the AST guard in `tests/test_tensorflow_stub_scoping.py` (no module-level `sys.modules` writes).


**Status: fixed (test-only, 2026-11-23).** No product code changed. This is the
follow-up named in
[`local_ci_red_on_main_test_clock_and_tf_stub_2026_11.md`](local_ci_red_on_main_test_clock_and_tf_stub_2026_11.md)
§2. That fix made one test immune to the leak; this one removes the leak.

## Symptom

TensorFlow is optional (`requirements-optional.txt`), so the CNN-LSTM tests replace
it with `types.ModuleType` stubs. Three modules wrote those stubs into `sys.modules`
at module level, and two of them also bound their mocks onto the real engine modules
at module level:

| Test module | Module-level writes |
|---|---|
| `tests/test_cnn_lstm_worker.py` | `sys.modules["tensorflow*"]`, 13 names on `cnn_lstm_worker` |
| `tests/test_lstm_attention_worker.py` | `sys.modules["tensorflow*"]`, 14 names on `cnn_lstm_worker` |
| `tests/test_forecasting_lookahead.py` | `sys.modules["tensorflow*"]`, `TENSORFLOW_AVAILABLE`, `tf` and 5 layer names on `forecasting_engine` |

pytest imports every test module at collection time, before any test runs, and each
xdist worker collects the whole tree. Nothing undid those writes, so they applied to
every test in every worker, not just the three modules' own. Measured in a container
**without** TensorFlow, after importing the three modules the way collection does:

| Probe | Before | After |
|---|---|---|
| `sys.modules["tensorflow"]` | the stub (no `__file__`) | absent |
| `importlib.util.find_spec("tensorflow") is not None` | `True` | `False` |
| `importlib.machinery.PathFinder.find_spec("tensorflow") is not None` | `False` | `False` |
| `forecasting_engine.TENSORFLOW_AVAILABLE` / `.tf` | `True` / the stub | `False` / `None` |
| `cnn_lstm_worker.TENSORFLOW_AVAILABLE` / `.Input` | `True` / a `MagicMock` | `False` / unset |

## Effects

- `tests/test_tensorflow_lazy_import.py::test_isolation_off_guard_imports_tensorflow_before_pandas`
  ran in the slow step and failed. Its skip condition asked `find_spec`, and the stub
  answered "installed". #1301 changed that condition to `PathFinder`. It stays that way
  (it is the right question for a child interpreter), but it no longer has to work
  around the leak.
- At least 20 tests in other files set `monkeypatch.setattr(forecasting_engine,
  "TENSORFLOW_AVAILABLE", False)` defensively. Any test that didn't would have taken the
  CNN-LSTM path against `MagicMock` layers.
- `tests/test_cnn_lstm_worker.py` and `tests/test_lstm_attention_worker.py` bound
  differently configured mocks onto the same `cnn_lstm_worker` module. Whichever was
  collected last won for both, so each re-bound its mocks before every test to survive
  collection order.
- **A test that only passed because of the leak.**
  `tests/test_forecast_model_persistence.py::TestCnnLstmCacheConventionStamp` turns subprocess
  isolation off, so a cache refit takes the in-process branch. That branch runs
  `from tensorflow.keras.callbacks import EarlyStopping` before `Sequential`, which is the
  `refit` mock the tests assert on. Run alone, on `main` before this fix, 6 of its 9 tests
  failed (`Expected 'mock' to have been called once. Called 0 times.`): with no TensorFlow
  the import raised and the refit never reached `Sequential`. In a full run they passed
  only because `test_forecasting_lookahead.py`'s leaked fake supplied
  `tensorflow.keras.callbacks`. Removing the leak made them fail in the suite too. It was
  the only such dependent found (`-n 4` over every TF-related file, then the full gate).
- An earlier form of the same leak, stubs without a `__spec__`, made `transformers`'
  `find_spec` probe raise. It was one reason `TestFinbertOpenMPCoexistence` moved into a
  child process (`docs/known_issues/pytorch_lightgbm_libomp_collision.md`). Adding a
  spec there fixed the crash, but turned it into the silent "TensorFlow is installed"
  answer described above.
- `tests/test_forecasting_lookahead.py` imported `forecasting_engine` *under* the stub.
  In a run where it was the first importer, the engine's own import-time probe
  (`find_spec`, used when `CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED` is on, the default)
  recorded `TENSORFLOW_AVAILABLE = True` for good.

## Fix

`tests/_tensorflow_stub.py::scoped_tensorflow_stub(stubs, target, bindings)` installs
the stubs with `MonkeyPatch.setitem(sys.modules, ...)` and the bindings with
`MonkeyPatch.setattr(..., raising=False)`, and undoes both on exit. `raising=False`
matters because `cnn_lstm_worker` defines no layer names at all when TensorFlow is
missing, so the undo has to delete them again.

Each of the three modules:

1. imports its engine module **as-is**, so the import-time state is the real
   environment's;
2. lists its stubs (`_TF_STUBS`) and bindings (`_WORKER_BINDINGS` /
   `_ENGINE_BINDINGS`);
3. applies them from a `scope="module", autouse=True` fixture.

pytest tears down a module-scoped fixture before it runs a test from another module.
That holds under `--dist loadgroup` too, where tests from different modules interleave
on one worker. So the fake exists only while the module's own tests run. The stub is
still needed at call time: `forecasting_engine.run_cnn_lstm_forecast`'s legacy branch
runs `from tensorflow.keras.callbacks import EarlyStopping` inside the function. The
per-test re-binds are gone, because each module now applies its own mocks.

`tests/test_cnn_lstm_isolation_dispatch.py` already scoped its stub per test with
`monkeypatch.setitem` and needed no change. `TestCnnLstmCacheConventionStamp`'s `cache`
fixture now does the same. It installs its own `tensorflow`, `tensorflow.keras` and
`tensorflow.keras.callbacks` stubs (`stub_module`, with a `MagicMock` `EarlyStopping`) via
`monkeypatch.setitem`. The file passes alone (39 passed) and after the lookahead file (72).

**Import of real TensorFlow.** On a machine that has TensorFlow installed, a
single-file run of these modules now imports it once, as
`tests/test_cnn_lstm_process_pool.py` already did in every full run. No TensorFlow op
runs in the pytest process. Both known deadlocks need a real multi-threaded op such as
`.fit()` (`docs/known_issues/cnn_lstm_tf_deadlock.md`).

## Regression coverage

`tests/test_tensorflow_stub_scoping.py`:

- It imports the three modules (what collection does) and asserts:
  - no stub object is left in `sys.modules`;
  - `importlib.util.find_spec` agrees with `PathFinder`;
  - no mock is left bound on `cnn_lstm_worker` / `forecasting_engine`;
  - without TensorFlow on disk, both `TENSORFLOW_AVAILABLE` flags are `False`.
- An AST guard fails if any module under `tests/` writes `sys.modules` (assignment,
  `del`, `update`/`setdefault`/`pop`) in code that runs at import time, meaning the
  module body, blocks and class bodies, not functions. Code inside child-process script
  strings is not parsed.

Mutation-checked:

| Mutation | Fails |
|---|---|
| A module-level `sys.modules["tensorflow"] = ...` put back | the leftover-fake check, the `find_spec` check and the guard |
| The helper writing `sys.modules` directly, so nothing undoes it | the leftover-fake and `find_spec` checks (the module's own tests still pass) |
| Module-level `forecasting_engine.Sequential` / `TENSORFLOW_AVAILABLE` bindings put back | the names and flag checks |

Against the old versions of the three modules, all 5 tests fail. Three fail on the
leak itself: the `find_spec` check, the flag check and the guard. The other two fail
with an `AttributeError`, because the old modules have no `_TF_STUBS` /
`_WORKER_BINDINGS` names.

To reproduce, restore the old modules from the parent of the fix commit, then run the
test:

```bash
git checkout <fix-commit>^ -- tests/test_cnn_lstm_worker.py tests/test_lstm_attention_worker.py tests/test_forecasting_lookahead.py
```

```bash
pytest tests/test_tensorflow_stub_scoping.py
```
