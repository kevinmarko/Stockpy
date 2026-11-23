# Walkthrough: scoping the fake `tensorflow` in the CNN-LSTM tests

## What was wrong
Three test modules faked TensorFlow by writing into `sys.modules`, and two also
overwrote names on `cnn_lstm_worker` / `forecasting_engine`, all at module top level.
pytest runs every test module's top-level code during collection, before the first
test, and each xdist worker collects the whole tree. So the fake was in place for every
test in every worker, not just these three modules' own tests.

Probe with no TensorFlow installed, after importing the three modules:

| | before | after |
|---|---|---|
| `importlib.util.find_spec("tensorflow")` found | True | False |
| `forecasting_engine.TENSORFLOW_AVAILABLE` | True | False |
| `cnn_lstm_worker.TENSORFLOW_AVAILABLE` | True | False |
| `cnn_lstm_worker.Input` | MagicMock | unset |

## Why a module-scoped fixture works
pytest keeps a stack of active scopes. When the next test belongs to a different module,
it tears down the current module's module-scoped fixtures first. Under
`--dist loadgroup`, tests from different modules interleave on one worker, and the
fixture is simply set up and torn down again around each run of tests. So the fake
exists exactly while the owning module's tests run. `MonkeyPatch` records the original
value, or that there was none, before every change, and restores it on exit:
- `setitem` on a missing key deletes the key again;
- `setattr(..., raising=False)` on a missing attribute deletes it again.

The second case matters: when TensorFlow isn't installed, `cnn_lstm_worker` never
defines `Input` and the other layer names.

## Why import the engine modules without the stub
If the stub is in `sys.modules` when a test module is the *first* to import an engine,
the engine records the fake at import time, and that can't be undone afterwards. Both
engines do this:
- `forecasting_engine`'s `find_spec` probe records `TENSORFLOW_AVAILABLE = True`;
- `cnn_lstm_worker` binds the mocks as its own names.

Importing as-is gives the real environment's state. The fixture then swaps the mocks in
for the module's own tests. On a machine with TensorFlow this imports it once, as
`tests/test_cnn_lstm_process_pool.py` already did. No TensorFlow op runs in-process.

## The race that went away
Both `cnn_lstm_worker` test files bound differently configured mocks onto the same
module. Whichever was collected last won for both, so each re-bound its mocks before
every test. With module-scoped bindings each module applies its own mocks, and the
per-test re-binds are removed.

## The test that was leaning on the leak
Removing a leak can break tests that silently needed it. Running every TF-related file
together under `-n 4` showed 6 failures in
`tests/test_forecast_model_persistence.py::TestCnnLstmCacheConventionStamp`. Those 6
failed **alone on the old code too**: they pass only when `test_forecasting_lookahead.py`
has been imported into the same process. With isolation forced off, a refit runs
`from tensorflow.keras.callbacks import EarlyStopping` before it reaches the `Sequential`
mock under test. The fixture now installs that module itself, scoped by `monkeypatch`.

## Guard
`tests/test_tensorflow_stub_scoping.py::test_no_test_module_writes_sys_modules_at_module_level`
walks code that runs at import time: the module body, the bodies of `if`/`for`/`with`/
`try` blocks, and class bodies, but not function bodies. It flags any `sys.modules`
subscript assignment or `del`, and any `update`/`setdefault`/`pop` call. It found no
other offender in `tests/`. A write inside a child-script string is not parsed, so the
`transformers` stub in `tests/test_news_catalyst.py`'s child script stays allowed.

## Verification
See the PR body for the `scripts/local_ci.py --profile pr` table and the mutation checks.
