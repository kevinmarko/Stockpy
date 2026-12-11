# Known issue (fixed): CNN-LSTM forecaster deadlocks on TensorFlow eager execution

> **Archived context (2026-12).** The CNN-LSTM forecaster this write-up is about was archived: `generate_forecast` stopped calling it (PR A) and its code moved to `legacy/` (PR B: `legacy/forecasting/cnn_lstm_forecaster.py`, `legacy/cnn_lstm_worker.py`, `legacy/cnn_lstm_process_pool.py`). The settings, files and tests named below that no longer exist are listed in `legacy/README.md` ("CNN-LSTM forecaster archive"). Kept for the history of why it was archived and how the TensorFlow problems were handled.


**Update (2026-11-22): the Fix-2 guarded `import tensorflow` now runs only when
isolation is off.** See "2026-11-22: guards conditional on isolation being off"
near the end. No change to the deadlock fix itself.

**Status (Round 8, 2026-08-04): a second, distinct deadlock found and fixed
inside the Round 5-7 isolation mechanism itself.** Unrelated to the Abseil
ODR collision below (reproduces with pandas/pyarrow never imported in the
worker at all) — `multiprocessing`-based worker processes
(`ProcessPoolExecutor`, with or without an `initializer=`, or a bare
`multiprocessing.Process`) reliably deadlock the first real TensorFlow op
they run whenever TensorFlow is resolved via a separate module rather than
code running directly as that process's own `__main__`. `cnn_lstm_process_pool.py`
now launches workers with `subprocess.Popen` instead of `multiprocessing` —
the one pattern verified safe across repeated trials of the real training
shape. See "Round 8" below for the full ablation matrix and fix. Discovered
via `tests/test_phase5_models.py::test_sf_garch_lstm_smoke` hanging; no
existing test exercised a real TensorFlow op through the real persistent
pool before this round, which is why it shipped undetected.

**Status (Round 7, 2026-07-31): fixed by default.** `CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED`
now defaults **`True`** (was `False`) — Round 6 (2026-07-27) verified subprocess
isolation end-to-end against the real native deadlock, on real production data,
in the exact macOS arm64 + Framework-Python + TF 2.21.0 + pyarrow 24.0.0
environment the deadlock was originally confirmed on (see "Round 6" below,
Attempt 18). That was the one caveat blocking this from being the default — Fix
1 (subprocess isolation, Round 5) was implemented and unit-tested but not yet
proven against the real deadlock. With that proof in hand, isolation is now the
default for every caller, not an opt-in only the three entry points that
remembered the Fix-2 import-order guard benefited from. See "Round 7" below for
the full rationale, what changed, and the honest residual: the underlying
Abseil ODR symbol collision between TensorFlow's and pyarrow's bundled libraries
(confirmed via `nm`, Round 1) is still physically present in both wheels —
Fix 3 (eliminating it at the source) remains "not actionable as a code change
this repository can make" per Round 5's due diligence — but production code no
longer creates the conditions for it to fire: every real fit/predict call now
runs inside a freshly-spawned worker process with a controlled import order,
regardless of what the calling process already imported. Tracked in
[issue #381](https://github.com/kevinmarko/Stockpy/issues/381). Discovered
2026-07-19/20 while enabling the CNN-LSTM forecaster path in
`forecasting_engine.py` (tracked in
[PR #377](https://github.com/kevinmarko/Stockpy/pull/377), which shipped only the
safe half — the idempotent `setup.sh` and the numpy-safe `requirements-optional.txt`
— and explicitly deferred this deadlock as follow-up work).

**Status history (superseded by Round 7 above, kept for the record):** Round 6
(2026-07-27) verified against the real native deadlock on real production data
— the production entry points (`main.py`, `main_orchestrator.py`,
`pipeline/production_steps.py`) were NOT exposed (protected by the Fix-2
import-order guard), but the underlying collision was still live and exactly
one wrong import away from reproducing for any OTHER entry point, ad-hoc
script, or notebook. That gap is what Round 7 closes.

Round 3's mitigation (reordering imports inside `forecasting_engine.py`, PR #387)
only prevents the deadlock when that module happens to be the first thing in the
whole process to trigger a `pandas`/`pyarrow` import — which is true in an isolated
test script, but **not true in `main.py`, `main_orchestrator.py`, or
`pipeline/production_steps.py`** (Round 4's finding). PR #387 remains merged (real,
harmless, a genuine partial improvement) and Round 5 keeps it — it's the
`else` branch used whenever `CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED=False`.

**Round 3 result, in one line:** the deadlock is triggered by *import order*, not
merely by which libraries are present. `pandas` (imported directly by
`forecasting_engine.py`, and transitively by `prophet`/`statsmodels`) eagerly
imports `pyarrow` purely to version-gate a feature flag — if that happens before
TensorFlow's own import, the first *real* (non-trivial, multi-threaded) TF eager op
deadlocks; if TensorFlow is imported first, the identical training call completes
cleanly. The fix — reordering `forecasting_engine.py`'s imports so `tensorflow` is
imported before `pandas`/`prophet`/`statsmodels` — is implemented and verified with
real, non-zero, non-hung forecasts produced end-to-end through the actual
`run_cnn_lstm_forecast()` code path (see "Round 3" below and
[PR #387](https://github.com/kevinmarko/Stockpy/pull/387)). CNN-LSTM itself is
still gated behind optional TensorFlow installation
(`requirements-optional.txt`, unchanged scope) — this fix removes the reason it
was kept dormant when TensorFlow *is* installed, but promoting TF to a default
dependency is a separate decision outside this doc's scope.

## Why this matters

`pipeline/production_steps.py` runs the forecasting step across the whole symbol
universe on **worker threads inside one process** (`ThreadPoolExecutor`), not
separate OS processes. If this deadlock reproduces in a real pipeline run, the
first CNN-LSTM fit would silently hang the entire forecasting cycle forever — no
crash, no log line, just stuck. That is a strictly worse failure mode than today's
`TENSORFLOW_AVAILABLE=False` graceful degradation (an honest all-zero result), so
CNN-LSTM must stay dormant until this is fixed.

## Environment

- macOS arm64 (Apple Silicon), macOS 26.5
- Python 3.12.12 via Homebrew's `python@3.12` — **the Framework build**. `.venv/bin/python3`
  is a symlink that resolves to
  `/opt/homebrew/Cellar/python@3.12/3.12.12_1/Frameworks/Python.framework/Versions/3.12/Resources/Python.app/Contents/MacOS/Python`,
  a GUI-capable `.app`-bundle launcher, not a plain CLI interpreter.
- `tensorflow==2.21.0`, which pulls in standalone Keras 3 (`keras==3.15.x` — `tensorflow.keras`
  is a compatibility shim in TF ≥2.16, not the bundled Keras 2 engine the code was
  originally written against).
- `pyarrow==24.0.0` (`requirements.txt`, first-class dependency, not incidental).

## Reproduction

```bash
./.venv/bin/pip install -r requirements-optional.txt   # installs tensorflow>=2.19
PYTHONPATH=. ./.venv/bin/python3 -c "
from data.historical_store import HistoricalStore
from forecasting_engine import ForecastingEngine

bars = HistoricalStore(readonly=True).get_bars('AAPL', lookback_days=504)
print(f'{len(bars)} bars pulled')
ForecastingEngine().run_cnn_lstm_forecast(bars, horizons=(10, 30, 60, 90), ticker='AAPL')
print('unreachable if the bug reproduces')
"
```

The process prints the bar count, then hangs indefinitely at 0% CPU. `ps -o stat`
shows `S` (sleeping/blocked), not `R` (running) — this is a **deadlock, not slow
training**. A stuck process burning CPU would at least indicate real (if slow) work;
0% CPU means it is blocked waiting on something that never arrives.

## Evidence, graded by rigor

Three attempts were made. Only the first has a confirmed matching native stack
trace — the other two share the *symptom* but were killed on a process-state
heuristic (`ps` showing `0.0% CPU` / `S`), not a verified identical stack frame.
Treating all three as strictly "the same bug" is currently an assumption backed by
one attempt's worth of hard evidence, not three.

### Attempt 1 — default environment (confirmed, full stack trace)

Captured via `sample <pid> 3` (1ms interval, 3-second window). The main thread
(`DispatchQueue_1: com.apple.main-thread`) sat in the **identical frame across all
2,601 samples** — zero variation over the full window:

<details>
<summary>Full native stack trace (main thread, 2601/2601 samples)</summary>

```
start (dyld)
  Py_BytesMain
    pymain_main
      Py_RunMain
        pymain_run_file → pymain_run_file_obj → _PyRun_AnyFileObject
          _PyRun_SimpleFileObject → pyrun_file → run_mod → run_eval_code_obj
            PyEval_EvalCode
              _PyEval_EvalFrameDefault → _PyObject_MakeTpCall → slot_tp_call
                _PyObject_Call_Prepend → _PyObject_FastCallDictTstate
                  _PyEval_EvalFrameDefault → method_vectorcall
                    [... nested Python call frames repeat several times ...]
                      _PyObject_MakeTpCall → cfunction_call
                        pybind11::cpp_function::dispatcher(...)                     (in _pywrap_tfe.so)
                          pybind11::cpp_function::initialize<...>::__invoke(...)     (in _pywrap_tfe.so)
                            tensorflow::TFE_Py_ExecuteCancelable_wrapper(...)        (in _pywrap_tfe.so)
                              TFE_Py_ExecuteCancelable(...)                          (in lib_pywrap_tensorflow_common.dylib)
                                TFE_Execute(...)                                     (in libtensorflow_cc.2.dylib)
                                  tensorflow::CustomDeviceOpHandler::Execute(...)
                                    tensorflow::EagerOperation::Execute(...)
                                      tensorflow::DoEagerExecute(...)
                                        tensorflow::EagerLocalExecute(...)
                                          tensorflow::EagerExecutor::SyncExecute(...)
                                            tensorflow::ExecuteNode::Run()
                                              tensorflow::EagerKernelExecute(...)
                                                tensorflow::KernelAndDeviceFunc::Run(...)
                                                  tensorflow::ProcessFunctionLibraryRuntime::RunSync(...)  (in libtensorflow_framework.2.dylib)
                                                    absl::Notification::WaitForNotification() const        (in libtensorflow_framework.2.dylib)
                                                      absl::Mutex::LockSlowWithDeadline(...)
                                                        absl::Mutex::Block(...)
                                                          AbslInternalPerThreadSemWait_lts_20250814          (in libarrow.2400.dylib)  ← see below
                                                            absl::synchronization_internal::PthreadWaiter::Wait(...)
                                                              _pthread_cond_wait
                                                                __psynch_cvwait                              (libsystem_kernel.dylib)
```

</details>

Simultaneously, every worker thread sampled was idle: `start_wqthread → _pthread_wqthread
→ __workq_kernreturn` (libdispatch/GCD workqueue signature, not Eigen's own
`pthread_cond_wait` spin — see the correction below). The aggregate "sort by top of
stack" counts across all threads (83,232 `__psynch_cvwait` + 2,601 `__workq_kernreturn`,
both well above the 2,601-per-thread baseline of a single example thread) imply on
the order of **30+ idle worker threads**, none ever dispatched. A full pool sitting
permanently idle while the main thread waits on exactly one of them is the real
anomaly — some idle threads is normal TF behavior; *all* of them staying idle forever
is not.

`lsof` on the stuck process confirmed every TF/h5py/numba/llvmlite/arch shared
library was already mapped — this is **not** an import-time hang, it happens during
actual eager op execution (the first kernel dispatched inside `run_cnn_lstm_forecast`,
consistent with either model construction or the very first training step).

`quant_platform.db` (confirmed `PRAGMA journal_mode=WAL`) was separately open
read-write by an unrelated, actively-running production daemon
(`desktop.orchestrator_daemon --interval 300`) at the time. Ruled out as the cause:
WAL-mode readers don't block on writers, and the verification script's own DB read
(a readonly `HistoricalStore` connection) had already completed — the bar-count print
line succeeded — before the hang began.

### Attempts 2 and 3 — env-var fixes, symptom-only evidence

Two standard fixes were tried, neither resolved it, but neither has a confirmed
matching stack trace (both were killed on the same `ps` heuristic, not a re-sampled
trace):

- **Attempt 2**: `TF_NUM_INTEROP_THREADS=1 TF_NUM_INTRAOP_THREADS=1 OMP_NUM_THREADS=1`
  (the standard fix for thread-pool oversubscription / GCD contention). Same hang
  signature.
- **Attempt 3**: `TF_USE_LEGACY_KERAS=1` + the `tf-keras==2.21.0` package (forcing
  the pre-Keras-3 `tf.keras` compatibility engine instead of standalone Keras 3 —
  TF's own documented escape hatch for Keras-3-migration regressions). Reproduced
  twice (once before an unrelated machine reboot destroyed the process/logs, once
  after on a fresh identical script). The post-reboot run's log reached the same
  "bars pulled" print with a different row count (504 vs. 346) and one extra benign
  DB-fallback warning — that is **not** evidence of reaching further into different
  code; both attempts hang at the identical logical point (entry into
  `run_cnn_lstm_forecast`), the differing numbers just reflect incremental-cache
  state at the time, unrelated to the deadlock.

## What's actually confirmed vs. still a hypothesis

**Confirmed, directly, by binary inspection** — not assumed: TensorFlow and PyArrow
each ship an independently-compiled copy of the *identical-versioned* Abseil
synchronization primitive:

```
$ nm .venv/lib/python3.12/site-packages/tensorflow/libtensorflow_framework.2.dylib | grep SemWait
0000000001677108 T _AbslInternalPerThreadSemWait_lts_20250814

$ nm .venv/lib/python3.12/site-packages/pyarrow/libarrow.2400.dylib | grep SemWait
0000000001291a3c T _AbslInternalPerThreadSemWait_lts_20250814
```

Both `T` (defined, not just referenced) in their respective library. This is a
genuine ODR (One Definition Rule) violation: two separately-compiled copies of the
same synchronization primitive exist in one process, and the stack trace shows
TensorFlow's own `Mutex::Block` call resolving into **Arrow's** copy rather than
its own — dyld crossed the wires. `pyarrow>=15.0.0` is a first-class
`requirements.txt` dependency (installed version 24.0.0 matches `libarrow.2400.dylib`'s
"2400" exactly), so this is present in every real run of this codebase, not an
artifact of the verification script.

**Not yet confirmed — two live theories:**

1. **Framework-build Python / GCD main-thread integration.** Homebrew's `python@3.12`
   ships as a `.app`-bundle Framework build whose main thread is a GCD
   `com.apple.main-thread` serial dispatch queue — a known general class of macOS
   issue for GUI-capable Python builds running heavy native multithreaded C++
   extensions. One refinement worth noting: the idle worker threads' stack signature
   (`__workq_kernreturn`, a libdispatch/GCD-managed workqueue thread) is *not* what
   TF's own Eigen threadpool normally shows (a raw `pthread_cond_wait` inside Eigen's
   own spin loop) — this points more specifically at a GCD-integrated component such
   as Apple's Accelerate/vecLib BLAS backend (which TF's macOS build commonly
   delegates linear algebra to, and which itself uses GCD internally) rather than TF's
   threading model in general.
2. **Abseil ODR violation via the confirmed symbol collision above.** If construction
   of the `Notification`/`Mutex` happens via one compiled copy's code path and the
   wait happens via the *other* copy (exactly the kind of crossover the stack trace
   shows), the two could disagree about internal state such that a signal is set but
   never observed by the waiter. This is a well-documented bug class across the
   TF + pyarrow + grpc ecosystem when multiple wheels vendor different builds of the
   same Abseil version without hiding their symbols.

The evidence doesn't cleanly discriminate between these — both would produce an
identical outward hang. See Attempts 4-6 below, which executed exactly this
discriminator and produced a surprising result: **neither theory reproduces the
hang in isolation.**

### Attempts 4-6 — the discriminator experiments (executed 2026-07-20)

The binary-search experiment proposed above was run, plus one further narrowing
step. All three completed cleanly — **no hang in any of them**:

| # | Script | Result |
|---|---|---|
| 4 | `import tensorflow` only, one trivial eager op (`tf.constant(1) + tf.constant(1)`) | ✅ Completed instantly. |
| 5 | `import pyarrow` then `tensorflow`, same trivial op | ✅ Completed instantly. |
| 6 | The **real** `Sequential([Conv1D, MaxPooling1D, LSTM, Dense])` architecture, real `.compile()` + `.fit()` call (50 epochs, `validation_split=0.2`, `EarlyStopping`) on synthetic random data shaped to match production (`X: (160, 60, 10)`, `Y: (160, 4)`) — **no** `pyarrow`, `numba`, `arch`, or `HistoricalStore` in the process at all | ✅ `model.fit()` returned, `model.predict()` produced a real result. |

This is a meaningfully different outcome than the two theories predicted. Both
theory 1 (bare Framework-Python/GCD vs. any TF eager op) and theory 2 (mere
co-loading of PyArrow) are now **disconfirmed in their simplest form** — a trivial
op runs fine in both cases, and even the *real* model architecture with the *real*
`.fit()` training call runs fine in total isolation from PyArrow, numba, and arch.

**What this actually establishes:** the deadlock requires something specific to
the *full* combination present in `forecasting_engine.py`'s real import graph and
execution context — not TensorFlow/Keras training in isolation, and not merely
PyArrow being co-loaded. The confirmed Attempt-1 trace still stands (the hang is
genuinely inside TF's eager execution, not in numba/pandas-ta feature engineering
beforehand), so the trigger is some interaction between TF's eager execution and
one or more of the other libraries loaded before it in the real code path — numba/
llvmlite (via `pandas_ta`), `arch` (GARCH), h5py, SQLAlchemy, or some combination,
possibly still involving the confirmed Abseil/PyArrow ODR collision but only when
triggered alongside something else. The Abseil symbol-collision finding (directly
confirmed via `nm`, see above) is not disconfirmed by this — Attempt 5 shows mere
*presence* of PyArrow isn't sufficient on its own, which narrows the collision's
role without ruling it out as a contributing factor once other pieces are present.

## Round 3 (2026-07-20): the recommended next step, executed — root cause found, fix verified

### Attempt 7 — the recipe as literally written (300 rows): a false negative caused by a separate, real bug

Running the exact recipe above (`PYTHONPATH=. .venv/bin/python3 -u` script, real
`forecasting_engine.ForecastingEngine`, 300 synthetic rows, `horizons=(10, 30, 60,
90)`) **did not hang** — but it also never reached `model.fit()`. It returned
`{10: 0.0, 30: 0.0, 60: 0.0, 90: 0.0}` in well under a second, which looks like a
"clean run" but is actually the `zero_result` sentinel from a silent early return.

Root cause of the false negative: `run_cnn_lstm_forecast`'s insufficient-history
gate (`forecasting_engine.py` ~line 609,
`if len(df_features) < n_reserve + lookback + 10: return zero_result`, where
`n_reserve = lookback + max_h = 60 + 90 = 150`) requires only 220 rows to pass, but
`make_direct_multistep_windows` (~line 472) needs the **train** slice
(`len(df_features) - n_reserve`) to itself be `>= n_reserve` to build even one
supervised window — i.e. the true minimum is `2 * n_reserve = 300` rows, not 220.
With exactly 300 raw bars, `build_lstm_features` drops ~21 warm-up rows, leaving
279 — enough to pass the gate (220) but not enough to build a single window (300),
so `make_direct_multistep_windows` returns empty arrays and
`if len(X_seq) == 0: return zero_result` fires silently with **no exception, no log
line** (this is a distinct code path from the caught-and-logged `except Exception`
at the bottom of the function). **This is a real, separate, previously-unknown
latent bug** in the production gate — worth its own fix, but out of scope for this
deadlock investigation since it never affects the ~504-day (`BARS_BACKFILL_DAYS`)
real-data path this codebase actually uses; flagged as a follow-up.

### Attempt 7c — corrected recipe (600 rows): reproduces the deadlock on pure synthetic data

Re-running the same real `ForecastingEngine` with 600 synthetic rows (579 after
feature dropna, comfortably above the true 300-row minimum) actually reached
`model.fit()` — and **hung**, sustained 0% CPU / `S` state for 2m38s before being
killed. A fresh `sample <pid> 3` capture showed the **identical** stack signature to
Attempt 1 (2577/2577 samples pinned to one frame):

```
TFE_Execute (libtensorflow_cc.2.dylib)
  → tensorflow::EagerKernelExecute → ... → ProcessFunctionLibraryRuntime::RunSync
    → absl::Notification::WaitForNotification() (libtensorflow_framework.2.dylib)
      → absl::Mutex::Block → AbslInternalPerThreadSemWait_lts_20250814 (libarrow.2400.dylib)
        → PthreadWaiter::Wait → _pthread_cond_wait → __psynch_cvwait
```

34 total threads sampled: 1 main thread stuck as above, 32 idle in
`Eigen::ThreadPoolTempl::WaitForWork`, 2 idle in GCD `__workq_kernreturn` — the same
"full idle pool, main thread deadlocked waiting on one of them" shape as Attempt 1.

**This directly answers the question the recommended next step was designed to
answer: the deadlock reproduces on pure synthetic data through
`forecasting_engine.py`'s real import graph and execution context. It is NOT
something about the real AAPL data path, `HistoricalStore`, or the real database.**

### Attempts 8–13 — narrowing beyond Attempts 4-6: the real trigger is import ORDER, not import PRESENCE

Attempts 4-6 (previous round) concluded that neither "TF alone" nor "TF + PyArrow"
reproduces the hang with a *trivial* op, and that even the real Conv1D/LSTM
architecture with a real `.fit()` call runs clean *in isolation from PyArrow*. Round
3 re-examined that isolation and found it was never actually achieved:

| # | Script | Result |
|---|---|---|
| 8 | `statsmodels` (ARIMA + ExponentialSmoothing, actually `.fit()`) + `sklearn.MinMaxScaler` + TF, real Conv1D/LSTM/Dense `.fit()` | **Hung** (fresh matching stack trace, `libarrow.2400.dylib` symbol present). |
| 9 | Instrumented import trace: `sys.modules` checked after each import in Attempt 8's sequence | `pyarrow` appears in `sys.modules` immediately after `from statsmodels.tsa.arima.model import ARIMA` — **before sklearn or tensorflow are even imported**. |
| — | `python3 -c "import pandas as pd"` alone, nothing else | `pyarrow` already in `sys.modules` afterward. Confirmed: **pandas 2.3.3's `pandas.compat.pyarrow` unconditionally does `import pyarrow as pa` at pandas-import time**, purely to version-gate a feature flag — regardless of whether any Arrow-backed dtype is ever used anywhere in this codebase (it never is). |
| 10 | `pandas` alone (no statsmodels/sklearn) + TF, real `.fit()` | **Hung** (sustained 0% CPU, 1m50s+). |
| 11 | Explicit `import pyarrow` (PR #386's own Attempt 5 import) + TF, but a **real** `.fit()` instead of Attempt 5's trivial op | **Hung**, reproduced twice (2/2). This means Attempt 5's "no hang" result was a property of the *trivial op*, not of PyArrow's absence — Attempt 5 never actually tested a real training call. |
| 12 | Clean baseline: `numpy` + `tensorflow` only (**no** explicit pandas/pyarrow import at all) + real `.fit()` | **No hang**, 3/3 repeat runs, ~0.8-0.9s each, real predictions returned. |
| — | `lsof` on the Attempt-12 process | **Surprise**: `libarrow.2400.dylib` (and the rest of PyArrow's native libraries) were already mapped into the process, and `'pyarrow' in sys.modules` was `True` — **merely `import tensorflow` transitively imports and fully initializes the real `pyarrow` package** in this dependency set, with no pandas or pyarrow import anywhere in the user script. |
| 13 | Import-**order** swap: `import tensorflow` FIRST, `import pandas` SECOND (pandas finds pyarrow already in `sys.modules` from TF's own transitive import and just rebinds the name — no re-initialization), then real `.fit()` | **No hang**, 3/3 repeat runs, real predictions each time. |

**What this establishes, correcting the previous round's interpretation:** PyArrow's
native libraries are *always* loaded once TensorFlow is imported in this dependency
set (TF 2.21.0 + pyarrow 24.0.0, macOS arm64) — Attempts 4 and 5 never had a true
"PyArrow-absent" baseline, they only ever tested a trivial op, which apparently
never engages the code path where the collision matters. The real, load-bearing
discriminator is **which library's Python-level module initialization happens
first**: when `pandas` (or an explicit `import pyarrow`) runs its own full
Python-level init *before* TensorFlow's, the two libraries' independently-compiled
copies of `AbslInternalPerThreadSemWait_lts_20250814` end up in a state where a real
multi-threaded TF eager op (Conv1D/LSTM `.fit()`, not a trivial constant-add) can
signal a `Notification` that the waiting thread never observes. When TensorFlow's
own import runs first — whether or not `pandas`/`pyarrow` are imported afterward —
this does not happen, 3/3 clean runs with no counterexample found. `prophet`
(confirmed installed, v1.3.0, itself pandas-based) was also confirmed to trigger the
same transitive pyarrow-before-TF ordering in the *original* file, since its `try`
block sits before the `tensorflow` `try` block — so the fix has to move TF's import
above **both** `pandas` and `prophet`, not just the explicit `import pandas as pd`
line.

This is consistent with — and sharpens rather than contradicts — the confirmed
Abseil ODR collision (`nm` evidence, unchanged from the original writeup): the
collision is real and always latent once both libraries are loaded, but it only
*manifests* as an observable deadlock when (a) a substantial multi-threaded TF eager
op actually exercises the racing code path, and (b) PyArrow's own Python-level
initialization — not just its `.dylib` being mapped — ran before TensorFlow's.

**Caveat on determinism:** this is empirically a very strong, repeatable pattern (5/5
hangs across every "pyarrow-initialized-before-TF + real training" trial; 6/6 clean
runs across every "TF-initialized-first" trial, whether or not pandas followed) but
the underlying bug class (a race on a duplicated synchronization primitive) is not
guaranteed deterministic in principle. No counterexample was observed in this round,
but treat "import TF first" as a very strong empirical mitigation rather than a
mathematically proven guarantee.

### The fix

`forecasting_engine.py`'s import block was reordered so the `tensorflow`/`keras`
`try/except` runs first — before `numpy`, `pandas`, `statsmodels`, `scikit-learn`,
and `prophet` — with `TENSORFLOW_AVAILABLE` computed exactly as before and no
behavioral change to any other forecaster. See
[PR #387](https://github.com/kevinmarko/Stockpy/pull/387) for the exact diff.

### End-to-end verification

With the reordered import applied to the real `forecasting_engine.py` (not a copy —
verified against the actual file on the fix branch), the exact Attempt-7c synthetic
recipe (600 rows, `horizons=(10, 30, 60, 90)`, driven through `ForecastingEngine()
.run_cnn_lstm_forecast(...)`) now returns real, varied, non-zero predictions in
~1-2 seconds, e.g.:

```
RESULT={10: 177.996..., 30: 163.417..., 60: 168.583..., 90: 159.735...}  (took 1.5s)
```

Reproduced 4/4 across the isolated microbenchmark (Attempt 13) and the real-module
test (Attempts 14/15), with zero hangs. The full existing test suite for
forecasting was also re-run against the fix (`tests/test_forecasting_engine.py`,
`tests/test_forecasting_lookahead.py`, `tests/test_forecasting_improvements.py`,
`tests/test_forecast_model_persistence.py`, `tests/test_forecast_parallel.py`,
`tests/test_forecasting_engine_config_loader.py`, everything matching `-k forecast`
repo-wide, plus `test_bug_fixes.py`/`test_engine_context.py`/
`test_sector_forecast_backtest.py`/`test_forecast_tracker.py`/
`test_forecast_skill_uplift.py`/`test_quantitative_models.py`/`test_metrics_api.py`/
`test_advisory.py`) — **all passing, zero failures**, confirming the reorder has no
observable effect on any other forecaster or on the mocked-TensorFlow test suite
(those tests inject a mock into `sys.modules['tensorflow']` before importing
`forecasting_engine`, so internal import order within the module is irrelevant to
them).

### Follow-up flagged, not fixed here

The insufficient-history gate bug found in Attempt 7 (`forecasting_engine.py` ~line
609 undercounts the rows required for `make_direct_multistep_windows` to produce
any training windows when `max(horizons)` is large relative to available history —
true minimum is `2 * (lookback + max_h)`, the gate only checks
`lookback + max_h + lookback + 10`) is real but does not affect the production
504-day backfill path; it's flagged as a separate, smaller follow-up rather than
bundled into this fix.

## Round 4 (2026-07-20): independent verification reveals the Round 3 fix is insufficient

PR #387 was merged based on Round 3's end-to-end verification. An independent
re-verification (separate from the agent that did Round 3, run against the actual
merged code on `main`, not a branch) caught a gap in that verification's test
harness: **every Round 3 test script imported `forecasting_engine` (or
`ForecastingEngine`) as the first thing in the process**, before ever touching
`pandas`/`numpy` itself. That matches Round 3's own reproduction scripts, but not
how this codebase's real entry points actually work.

### The gap, demonstrated directly

Two scripts, otherwise byte-for-byte identical (600-row synthetic data, default
`horizons=(10, 30, 60, 90)`, real `ForecastingEngine().run_cnn_lstm_forecast(...)`),
differing only in whether the *caller* imports `pandas`/`numpy` before or after
importing `forecasting_engine`:

```python
# v1 — hangs (confirmed via a fresh native stack trace, identical to Attempt 1)
import pandas as pd
import numpy as np
from forecasting_engine import ForecastingEngine   # too late — pandas already
                                                     # pulled in pyarrow
```

```python
# v2 — works (real, varied, non-zero result: {10: 150.43, 30: 150.98, 60: 151.55, 90: 151.72})
from forecasting_engine import ForecastingEngine   # first — pandas/numpy imported after
import pandas as pd
import numpy as np
```

This confirms the Round 3 mechanism precisely (import order, not import presence)
**and** confirms it operates at **process scope, not module scope** —
`forecasting_engine.py`'s internal reordering only has an effect if nothing else in
the process already triggered a `pandas`/`pyarrow` import first. It cannot "undo" an
import that already happened before `forecasting_engine.py` itself was ever reached.

### Real exposure: the actual entry points import pandas first

```
pipeline/production_steps.py:8   import pandas as pd     (before any forecasting_engine import)
main_orchestrator.py:34          import pandas as pd     (before any forecasting_engine import)
main.py                          imports pandas near the top as well
```

`pipeline/production_steps.py` is the actual production forecasting step
(`ForecastingStep.run` → `_forecast_one` → `generate_forecast` →
`run_cnn_lstm_forecast`, per the "Why this matters" section above). Since it
imports `pandas` at line 8, well before `forecasting_engine` is ever imported,
**the merged fix does not prevent the deadlock in the real pipeline.** The fix is a
real, verified mitigation for the narrow case of `forecasting_engine.py` being the
first module-with-heavy-deps imported in a process — which happened to be true of
every Round 3 test script, but is not true of `main.py`, `main_orchestrator.py`, or
`pipeline/production_steps.py`.

### What an actual fix needs

Given the constraint operates at process scope, options include (not yet
implemented or evaluated in depth):

1. **Import `tensorflow` at the very top of every real entry point** (`main.py`,
   `main_orchestrator.py`, and anything else that might transitively reach
   `run_cnn_lstm_forecast`) — before those files' own `pandas`/`numpy` imports.
   Fragile: couples unrelated entry points to one forecaster's internal dependency
   quirk, and silently breaks again if any new entry point is added or any existing
   one's import order shifts.
2. **Run CNN-LSTM training in a genuinely separate OS process** (e.g. via
   `multiprocessing` with a fresh interpreter, or `concurrent.futures.ProcessPoolExecutor`)
   spawned before that child process's own `pandas` import — sidesteps the
   process-wide constraint entirely since import order is scoped per-process, at
   the cost of IPC overhead and serialization of the model/data across the process
   boundary. Not yet attempted or evaluated.
3. **Eliminate the ODR collision at its source** — e.g. build/vendor a TensorFlow
   wheel that doesn't export the colliding Abseil symbol, or file/track upstream on
   `tensorflow`/`pyarrow` to fix the symbol visibility. Correct long-term fix, not
   actionable quickly.

PR #387 remains merged (it is a real, harmless, narrowly-effective improvement —
it does not regress anything and the reordering has zero effect on any other
forecaster), but **does not itself close this issue.** CNN-LSTM must stay dormant
until one of the above (or another approach) is implemented and verified against
the actual entry point(s) that reach `run_cnn_lstm_forecast` in production, not
just an isolated test script.

## Round 5 (2026-07-23): all three candidate fixes from Round 4, addressed

Round 4 listed three candidate approaches. All three were pursued in this round —
one shipped as a real, load-bearing fix; one shipped as cheap defense-in-depth;
one turned out to not be actionable as code, confirmed by direct investigation
rather than assumed.

### Fix 1 — process isolation (the actual fix; option 2 from Round 4)

`CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED` (`settings.py`, default `False`). When
`True`, `ForecastingEngine.run_cnn_lstm_forecast` runs the TF-touching work — the
Conv1D/LSTM/Dense `.fit()` + `.predict()` call, and the cached-model
`load_model()` + `.predict()` call — inside a persistent `multiprocessing`
**`spawn`** worker pool (`cnn_lstm_process_pool.py`) instead of in-process. All
pandas-dependent work (feature engineering, windowing, scaler fit/transform)
stays in the parent process unchanged — only plain numpy arrays and JSON-safe
primitives cross the process boundary, matching the confirmed evidence that the
hang is specifically inside TF's eager execution, not feature engineering.

**Why `spawn`, not the platform default (`fork` on Linux):** `fork()` clones the
parent's already-initialized memory, including whichever library already "won"
the process-wide symbol race — reproducing the exact bug inside the "fix." `spawn`
starts a genuinely fresh interpreter, so import order is scoped per-process and
therefore fully controllable regardless of what the parent already imported.

**The worker module (`cnn_lstm_worker.py`) lives at the repo root, not inside
`forecasting/`.** This was caught during implementation, not assumed correct up
front: `forecasting/__init__.py` eagerly imports `forecasting.forecast_tracker`,
which imports pandas. Had the worker module been placed inside that package,
`import forecasting.cnn_lstm_worker` in the fresh spawn process would have run
`forecasting/__init__.py` first — pulling in pandas before the worker module's own
`import tensorflow` line ever executed — silently reproducing the exact ordering
bug this fix exists to eliminate, in a way that would not have been obvious from
reading `cnn_lstm_worker.py` in isolation. The worker module's own docstring
documents this trap explicitly so it can't be reintroduced by a future refactor
that "tidies up" the module layout.

**Persistent pool, not spawn-per-call:** `pipeline/production_steps.py` fans
CNN-LSTM calls out across the whole symbol universe via a `ThreadPoolExecutor`
(see "Why this matters" above); spawning a fresh interpreter and re-importing
TensorFlow (multi-second cost) for every ticker would be prohibitively slow. The
pool (`CNN_LSTM_PROCESS_POOL_WORKERS`, default 1; recommended 3 for multi-core systems with sufficient RAM) is created once and reused
across tickers and cycles, with an explicit `initializer` that imports
`cnn_lstm_worker` (and, transitively, TensorFlow) the moment each worker process
starts — before any task is ever unpickled — rather than relying on pickle's
internal resolution order to happen to get this right.

**Failure handling:** any subprocess failure (timeout —
`CNN_LSTM_SUBPROCESS_TIMEOUT_SECONDS`, default 300s; a crashed/broken pool; a real
exception raised inside the worker) propagates as a normal Python exception,
which `run_cnn_lstm_forecast`'s existing outer `try/except` already catches and
degrades to the zero-result sentinel — no new dead-letter-resilience code needed,
the existing CONSTRAINT #6 guarantee already covers it. This is also the point of
the fix at a systems level: today, a hang is unbounded and unrecoverable (the
whole forecasting cycle stalls forever, silently); after this fix, a hang becomes
a bounded timeout that degrades to an honest zero result, matching every other
forecaster's existing failure mode.

**Default is `False`, deliberately.** This preserves today's exact in-process
behavior byte-for-byte — every existing test (including
`tests/test_forecasting_lookahead.py`'s `sys.modules['tensorflow']` mock, which
only works for in-process calls) continues to exercise the unchanged legacy path.
Flipping this on is an explicit operator decision, consistent with this
codebase's established opt-in-flag convention for anything that changes runtime
behavior (`ORCHESTRATOR_DAEMON_ENABLED`, `SIZING_CAP_ESCALATION_ENABLED`, etc.) —
and doubly appropriate here given Round 5 could not verify the fix against the
real native deadlock (see the status header above).

### Fix 2 — entry-point import reordering (defense in depth; option 1 from Round 4)

`main.py`, `main_orchestrator.py`, and `pipeline/production_steps.py` each gained
a guarded `import tensorflow` (no-op `ImportError` when TF isn't installed) placed
before their own `pandas` import — restoring, at the real entry-point level, the
protection PR #387's module-internal reorder always intended but Round 4 showed
doesn't reach production. `desktop/orchestrator_daemon.py` /
`desktop/daemon_runtime.py` needed no separate edit: neither imports `pandas`
directly, and `daemon_runtime.py`'s `import main_orchestrator` is the first thing
in that process to reach pandas transitively, so `main_orchestrator.py`'s own
reorder already covers the daemon path.

This remains exactly what Round 4 flagged it as: **fragile, whack-a-mole defense
in depth**, not the real fix — it silently stops protecting the process the
moment any new entry point is added or an existing one's import order shifts
again. It's included because it's cheap and harmless, and because it's the only
protection active for anyone who leaves `CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED`
at its default `False`.

### Fix 3 — the ODR collision at its source (option 3 from Round 4): investigated, not actionable as a code change

Round 4 flagged this as "correct long-term fix, not actionable quickly" without
elaborating. Round 5 did the actual due diligence rather than leaving that
assertion untested:

- **Is `pyarrow` even load-bearing, or could it just be dropped from
  `requirements.txt` (eliminating the collision from pandas's side entirely)?**
  No — confirmed via `grep`: `universe_engine.py` (`pd.read_parquet`/
  `to_parquet`) and `ml/data/store.py` (`to_parquet(..., engine="pyarrow")`,
  `read_parquet(..., engine="pyarrow")`) both do real Parquet I/O through pyarrow.
  It is a genuine first-class dependency (`requirements.txt: pyarrow>=15.0.0`),
  not incidental baggage that happened to be present in the original
  investigation's environment. Removing it would break real functionality.
- **Is there a version combination confirmed NOT to collide?** No such
  combination is known. Both `requirements.txt` (`pyarrow>=15.0.0`) and
  `requirements-optional.txt` (`tensorflow>=2.19`) are open-ended minimum-version
  pins, not exact pins — there is no currently-recorded "known-good" exact pair.
  Finding one would require re-running the Round 1-3 binary-inspection (`nm`) and
  reproduction methodology against several concrete version combinations on the
  real macOS arm64 + Framework-Python environment, which Round 5's environment
  cannot do (see the status header). Not attempted rather than attempted-and-failed
  — recorded honestly as such rather than fabricating a version pin this round
  couldn't verify.
- **Could the collision be suppressed via a linker/loader trick (symbol hiding,
  `RTLD_DEEPBIND`, etc.)?** Not pursued: the confirmed collision is a macOS `dyld`
  two-level-namespace issue (see Round 1's `nm`/stack-trace evidence), and the
  standard ELF/glibc mitigations for this bug class (e.g. `RTLD_DEEPBIND`) are
  Linux-specific and don't apply to `dyld`'s resolution model. A macOS-appropriate
  equivalent (e.g. re-linking or re-exporting symbols in a locally patched
  TensorFlow or pyarrow wheel) is real engineering work against upstream binaries
  this repo doesn't build, squarely matching Round 4's original "not actionable
  quickly" assessment — now confirmed by looking, not just asserted.

**Bottom line:** Fix 3 is not implemented, and per this investigation, isn't a
code change this repository can make. Fixes 1 and 2 are the actionable mitigations
this round could deliver; Fix 1 is the one that actually removes the process-scope
constraint, Fix 2 is a cheap secondary layer for when Fix 1 is left off.

## Round 6 (2026-07-27): real production data, live daemon's own `.venv` — the verification Round 5 asked for

Round 5's status header explicitly asked for someone to run
`CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED=True` against the real macOS arm64 +
Framework-Python + TF 2.21.0 + pyarrow 24.0.0 environment and confirm an
end-to-end forecast completes. This round did that — and went further, testing
against the exact `.venv` a live `desktop.orchestrator_daemon` process was
actively using at the time (confirmed via `lsof` on its PID), with real backfilled
AAPL price history (347 bars) rather than synthetic data.

### Setup

A fresh worktree had an empty `quant_platform.db` and no `.venv`; it was bootstrapped
by symlinking `.venv`/`.env`/`credentials.json` from the main checkout (same machine,
same TF 2.21.0 install) and copying a point-in-time snapshot of `quant_platform.db`
(copied, not symlinked or shared, specifically because the main checkout's
`quant_platform.db` was open read-write by a live, currently-running
`desktop.orchestrator_daemon` process at the time — sharing the file across
processes risks lock contention independent of anything below).

### Attempt 16 — naive test harness, default settings: reproduces Round 1 exactly, on real data

```python
from data.historical_store import HistoricalStore
from forecasting_engine import ForecastingEngine
bars = HistoricalStore(readonly=True).get_bars('AAPL', lookback_days=504)
ForecastingEngine().run_cnn_lstm_forecast(bars, horizons=(10, 30, 60, 90), ticker='AAPL')
```

`CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED` at its real `.env` default (`False`).
Bars pulled in 0.4s, then ~5s of real CPU activity (model construction), then
**sustained 0% CPU for the full 90s observation window** (`ps -o stat` showing
`SN`, never `R`) — the identical symptom to Round 1's Attempt 1 and Round 3's
Attempt 7c, now on real AAPL history instead of synthetic data. This is the
verification the Round 5 status line was waiting on: **the deadlock is
confirmed to reproduce on real production data in the real deployed
environment, not just synthetic data in an isolated test harness.**

### Attempt 17 — same harness, `CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED=True`: inconsistent results, traced to a harness bug

Re-running Attempt 16's script (still no `if __name__ == "__main__":` guard) with
isolation on first failed immediately with Python's standard `multiprocessing`
bootstrapping error (spawn re-imports `__main__`, which has no guard — a test
harness defect, not a code-under-test finding). Fixed by adding the guard, then:

- Calling `run_cnn_lstm_forecast()` alone (no other work in the process first):
  completed cleanly in 4.4s, real varied predictions
  (`{10: 251.0, 30: 236.1, 60: 308.2, 90: 346.5}`).
- Calling the *full* `ForecastingEngine.generate_forecast()` (which runs
  `run_arima_fit`/`run_holt_winters_fit` via `statsmodels` in the parent process
  before reaching the isolated CNN-LSTM call, matching the real per-ticker call
  shape) **hung again** — sustained 0% CPU past the full 300s
  `CNN_LSTM_SUBPROCESS_TIMEOUT_SECONDS` window, confirmed via a definitive 340s
  observation of both the parent PID and its spawned child PID. At exactly ~301s
  the timeout fired, logged a warning, degraded CNN-LSTM's contribution to zero,
  and `generate_forecast()` returned a complete, real, non-fabricated result
  (ARIMA/Monte Carlo/Holt-Winters/Prophet all populated) — CONSTRAINT #6 held,
  the cycle did not hang forever, it just took 5 minutes longer than it should
  have for that one symbol.

At this point it looked like Fix 1 (isolation) doesn't actually prevent the
collision when invoked through the real call shape — a materially worse finding
than Round 5 expected. That turned out to be half right and half a harness
artifact, resolved in Attempt 18.

### Attempt 18 — the actual discriminator: the *test harness's own* import order, not Fix 1, explains Attempts 16-17

Attempts 16 and 17's scripts both did `import pandas as pd` (directly, or
transitively via `from data.historical_store import HistoricalStore`) as
effectively the first heavy import in the process — never importing
`tensorflow` first. That is precisely the vulnerable ordering this whole doc is
about. Neither script carried the guard that `pipeline/production_steps.py` and
`main_orchestrator.py` already have at the top of their real files:

```python
try:
    import tensorflow  # noqa: F401
except ImportError:
    pass
```

Re-running Attempt 17's exact full-cycle `generate_forecast()` script with this
guard added as the literal first lines of the file, before `import pandas`:

| Config | Result |
|---|---|
| Guard present, isolation **off** (matches the real, live `.env`) | Clean, **1.7s**, full real result set (ARIMA/MC/Holt-Winters/CNN-LSTM-contributing/Prophet all populated). |
| Guard present, isolation **on** | Clean, **4.0s**, same real result shape. |

Both clean, both fast, both real. **The deadlock in Attempts 16-17 was entirely
attributable to the test harness's own import order, not to a gap in Fix 1.**
Once the calling process gets the order right — which the real entry points
already do — the collision does not manifest, with or without subprocess
isolation.

### Cross-check against the live daemon's actual history

`quant_platform.db`'s `pipeline_runs` table (the durable run-history store) was
read directly rather than trusted from memory: the live daemon (same `.venv`,
confirmed via `lsof`) had completed 4 `full`/`manual`-reason runs in the
preceding ~90 minutes, each 99-135 seconds, 33/33 symbols, zero errors,
`progress.json` showing `"state": "succeeded"` with the most recent finishing 6
minutes before this check. This is fully consistent with Attempt 18's clean
result and inconsistent with Attempts 16-17's hang ever occurring in the real
process — corroborating evidence, not just a single isolated re-test.

### What this changes, and what it doesn't

**Changes:** the production entry points (`main.py`, `main_orchestrator.py`,
`pipeline/production_steps.py`) are empirically confirmed — not just
theoretically expected — to be protected by their existing Fix-2 import guard,
against real data, in the real deployed `.venv`, corroborated by real operational
history. `CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED` does not need to be flipped to
`True` for these entry points to be safe from this specific failure mode today.

**Doesn't change:** the underlying Abseil ODR collision (Round 1/5's `nm`
evidence) is still unaddressed at its source (Fix 3, still "not actionable
quickly" per Round 5's due diligence). The protection is a process-wide,
first-import-wins guard with **zero enforcement** — nothing fails a build, a
lint pass, or a test if a future entry point, a debugging one-liner, a Jupyter
notebook, an agent-run repro script (as this round's own Attempts 16-17
demonstrate, written by an agent that knew about this exact doc and still got
it wrong on the first two tries), or an MCP tool invocation imports `pandas`
before `tensorflow` anywhere in the process. Every such omission reproduces the
hang deterministically (2/2 in this round). This is a narrower, more precise
risk than "CNN-LSTM might hang in production" — it is "CNN-LSTM hangs
deterministically the moment anything imports pandas before tensorflow in that
process, and today's protection is convention, not enforcement."

## Round 7 (2026-07-31): default flipped — the enforcement gap closed

Round 6 left one precise, correctly-scoped gap open: the three known production
entry points were empirically safe, but that safety was **convention** (a
guarded `import tensorflow` a developer has to remember to place above their
own `import pandas`), not **enforcement** — and Round 6's own Attempts 16-17
demonstrated exactly how easy that convention is to violate by accident, even
by an agent that had just read this doc. [PR #439](https://github.com/kevinmarko/Stockpy/pull/439)
closed part of that gap with a static AST test
(`tests/test_cnn_lstm_import_order.py`) that fails the build if the three
known files ever regress — real, useful, but by construction it can only ever
protect files on its own hardcoded `GUARDED_ENTRY_POINTS` list. It cannot
protect a fourth entry point nobody has written yet, an ad-hoc script, a
notebook, or an MCP tool invocation — exactly the blind spot Round 6's status
line called out.

### What changed

`settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED` now defaults **`True`**
(previously `False`). This was always understood to be "the actual fix that
removes the process-scope constraint" (Round 5's own framing) — the only
reason it stayed opt-in was that, as of Round 5, it had been verified against
the mocked test suite and the documented evidence, but explicitly **not**
against the real native deadlock on the real machine class that originally
reproduced it. Round 6 closed exactly that gap (Attempt 18: "Guard present,
isolation on | Clean, 4.0s, same real result shape" — a direct, real-deadlock,
real-production-data verification of the isolation path itself, not just the
import-order guard). With the blocking caveat resolved, there was no longer a
reason to leave the actual fix opt-in while a strictly weaker, unenforced
mitigation stayed the default.

With isolation on by default, every call into
`ForecastingEngine.run_cnn_lstm_forecast` — from any entry point, known or
not — runs its actual TF-touching work (fit/predict, or cached-model
load/predict) inside a freshly `spawn`-ed worker process
(`cnn_lstm_process_pool.py` / `cnn_lstm_worker.py`, built in Round 5). A
`spawn`-ed interpreter's import order is fully controlled by
`cnn_lstm_worker.py`'s own top-of-file `import tensorflow` regardless of
whatever the parent process already imported, so the deadlock's precondition
(TensorFlow's Python-level init losing a race to pandas/pyarrow's) can no
longer be constructed no matter which process reaches this code path first.
This is a strictly stronger guarantee than Fix 2's import-order convention:
Fix 2 protects three specific files that were edited to carry the guard; Fix 1
(now the default) protects the code path itself, unconditionally.

Fix 2 (the guarded `import tensorflow` in `main.py`/`main_orchestrator.py`/
`pipeline/production_steps.py`) and the Round 6 AST enforcement test
([PR #439](https://github.com/kevinmarko/Stockpy/pull/439)) are both left in
place, unchanged, as defense-in-depth for anyone who explicitly sets
`CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED=False` to opt back into the legacy
in-process path (e.g. to avoid the subprocess pool's warm-up cost, or while
debugging with an in-process breakpoint). Bounded, recoverable failure is
still the backstop either way: `CNN_LSTM_SUBPROCESS_TIMEOUT_SECONDS` (default
300s) caps any single isolated call, degrading to the zero-result sentinel
(CONSTRAINT #6) rather than hanging forever, even in the hypothetical case
that some other, as-yet-undiscovered collision reproduces inside the worker
process itself.

### Test suite changes

Flipping the default surfaced a real category of pre-existing tests that had
been implicitly relying on `CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED` defaulting
to `False`: `tests/test_forecasting_lookahead.py` and
`tests/test_forecast_model_persistence.py` both drive
`run_cnn_lstm_forecast` through an **in-process** monkeypatch of
`forecasting_engine.tf`/`Sequential` (a fake Keras stand-in) to keep training
instant and deterministic — a technique that only works for the in-process
path, since a real `spawn`-ed worker gets a fresh interpreter and never sees
the parent process's monkeypatches. Both files gained a file-wide
`autouse` fixture pinning `CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED=False` for
their own duration, so they keep testing the engine logic (scaler-fit
boundaries, seeding, purge/embargo, persistence cache-hit wiring) they were
actually built to test, independent of which process the fit runs in — that
dispatch question already has its own dedicated coverage in
`tests/test_cnn_lstm_isolation_dispatch.py`, which was updated in the other
direction: `test_isolation_disabled_by_default_uses_legacy_in_process_path`
(a name that stopped being true) was renamed to
`test_isolation_explicitly_disabled_uses_legacy_in_process_path` and now
patches the setting explicitly, and a new
`test_isolation_enabled_by_default_dispatches_to_subprocess` locks in the new
default with no override at all. `tests/test_forecasting_engine.py` and
`tests/test_quantitative_models.py` needed no changes — their CNN-LSTM-adjacent
tests already force `TENSORFLOW_AVAILABLE=False` or supply too little history
to reach the fit/predict dispatch point at all, so they never touch the
isolation branch either way.

`.env.example`'s `CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED` line was updated from
`false` to `true` to match; an operator's own `.env` that doesn't set this key
picks up the new code default automatically, and one that already set it
explicitly (either direction) is unaffected by this change.

### Verification

- `pytest -q -p no:randomly` on every test file that reaches
  `run_cnn_lstm_forecast`/`generate_forecast` (`test_cnn_lstm_import_order.py`,
  `test_cnn_lstm_isolation_dispatch.py`, `test_cnn_lstm_process_pool.py`,
  `test_cnn_lstm_worker.py`, `test_forecast_model_persistence.py`,
  `test_gui_env_io_cnn_lstm_keys.py`, `test_forecasting_lookahead.py`,
  `test_forecasting_engine.py`, `test_forecasting_engine_config_loader.py`,
  `test_forecasting_improvements.py`, `test_forecast_parallel.py`,
  `test_forecast_skill_uplift.py`, `test_forecast_tracker.py`,
  `test_quantitative_models.py::test_forecasting_engine_cnn_lstm_slicing_and_fallbacks`) —
  all passing.
- A second sweep across every test file that calls `generate_forecast()`
  without explicitly mocking TensorFlow (`test_advisory.py`,
  `test_advisory_dedup_wiring.py`, `test_advisory_pause_gate.py`,
  `test_bert_lla_lookahead.py`, `test_bug_fixes.py`,
  `test_dead_letter_resilience.py`, `test_metrics_api.py`,
  `test_pipeline_smoke.py`, `test_production_steps_forecast_columns.py`,
  `test_rationale_verbosity.py`, `test_sector_forecast_backtest.py`) —
  confirms none of them reach the CNN-LSTM fit/predict dispatch point with
  enough history to matter; all pass in under 10 seconds with no slowdown or
  hang from the new default.
- Full repo-wide `pytest -q -p no:randomly -m "not network"` re-run against
  the flipped default — see the introducing PR for the final pass count.

### What this doesn't change

Same honest bottom line as Round 5's own Fix 3 section, restated because it's
still true: the Abseil ODR symbol collision itself (Round 1's `nm` evidence —
`AbslInternalPerThreadSemWait_lts_20250814` defined in both
`libtensorflow_framework.2.dylib` and `libarrow.2400.dylib`) has not been
eliminated, cannot be eliminated by dropping either dependency (both are
load-bearing), and no linker/loader trick applies on macOS's `dyld` model.
What Round 7 changes is not the collision's existence but whether production
code ever creates the conditions for it to matter — by default, it no longer
does, for any caller. An operator who explicitly disables isolation
(`CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED=False`) is opting back into the
Round 6 risk profile in full, including for entry points the Fix-2 guard and
AST test don't cover.

## Round 8 (2026-08-04): a SECOND, distinct deadlock inside the isolated worker itself — Round 5-7's `multiprocessing` isolation replaced with `subprocess.Popen`

Discovered via `tests/test_phase5_models.py::test_sf_garch_lstm_smoke` hanging
in CI/local runs — `ml.models.sf_garch_lstm.SFGarchLSTMModel` (a Phase-5
model, not yet wired into any production caller) reuses
`cnn_lstm_process_pool.run_in_subprocess`/`cnn_lstm_worker.fit_predict_or_infer_lstm`,
the exact Round 5-7 isolation machinery, for its own LSTM backbone. The hang
looked, at first, like a simple gap: maybe this call site just needed the
same protection the CNN-LSTM forecaster already had. It was not that simple —
this round found that the Round 5-7 isolation mechanism itself has a second,
independent deadlock, unrelated to the Round 1 Abseil ODR collision, that
had gone undetected because **no existing test exercises a real TensorFlow
op through the real persistent pool** (`tests/test_cnn_lstm_worker.py` mocks
TensorFlow entirely; `tests/test_cnn_lstm_isolation_dispatch.py` mocks
`run_in_subprocess` itself; `tests/test_cnn_lstm_process_pool.py`, before this
round, only ran trivial non-TF functions through the real pool).

### First reproduction, and why it isn't the Round 1 collision

A minimal, `if __name__ == "__main__":`-guarded standalone script calling
`cnn_lstm_process_pool.run_in_subprocess(cnn_lstm_worker.fit_predict_cnn_lstm, ...)`
directly — the exact machinery Round 6/7 called "verified against the real
native deadlock" — reproduced the identical 0%-CPU-forever signature within
seconds, reliably, across repeated trials. Critically, **the reproducing
child process never imports pandas or pyarrow at all** — `cnn_lstm_worker.py`
is deliberately pandas-free (see its own docstring), so the Round 1 `nm`-
confirmed Abseil ODR collision (`AbslInternalPerThreadSemWait_lts_20250814`
defined in both `libtensorflow_framework.2.dylib` and `libarrow.2400.dylib`)
cannot be the mechanism here — that collision requires both libraries
loaded into the same process, and only one (`libtensorflow_framework`) ever
is in this reproduction. Something else, specific to `multiprocessing`
itself, was the cause.

Two working theories were tested and rejected before the real one:

1. **"TF needs a real warm-up op, not just an import, before real work"** —
   plausible by analogy to the already-documented faiss/libomp thread-pool
   fix elsewhere in this codebase (`data/rag_index.py::_cap_faiss_threads`).
   Adding a real `tf.linalg.matmul` call to the pool's `initializer=`
   callback fixed a small synthetic repro (epochs=3, hidden_dim=8) 3/3
   times — but failed against the real production parameters (epochs=50,
   hidden_dim=32): the worker hung again, this time even on the warm-up
   op's *own* tiny training call once it was placed inside `initializer=`.
2. **"It's specific to `ProcessPoolExecutor`"** — a bare `multiprocessing.Process`
   doing import+fit in one call, and a `ProcessPoolExecutor` with no
   `initializer=` at all (import+fit inside the submitted task itself),
   both completed the real training shape in seconds. This looked like the
   answer — until the SAME "no initializer, lazy import inside the task"
   pattern was retested with the target function living in a genuinely
   separate, real module (mirroring `cnn_lstm_worker.py`'s actual
   structure) instead of being defined directly in the test script's own
   `__main__`. It hung. So did a bare `multiprocessing.Process` under the
   same separate-module condition. `ProcessPoolExecutor` was never the
   variable — every test that "worked" had, by construction, defined its
   TF-touching function directly in the driver script being run as
   `__main__`.

### The actual dividing line: ablation matrix

Ten configurations, each launching the real training shape (epochs=50,
hidden_dim=32, ~91 supervised windows) through a fresh spawned/launched
process, in the exact macOS arm64 + Framework-Python + TF 2.21.0 + pyarrow
24.0.0 environment Round 6 used:

| # | Mechanism | Where TF import/warm-up runs | Result |
|---|---|---|---|
| 1 | `multiprocessing.Process` | function defined in driver's own `__main__` | **Clean, 5.2s** |
| 2 | `ProcessPoolExecutor`, no `initializer=` | function defined in driver's own `__main__` | **Clean, 4.1s** |
| 3 | `ProcessPoolExecutor`, `initializer=` (import-only) | separate `initializer=` callback | Hung (100% repro, original bug) |
| 4 | `ProcessPoolExecutor`, `initializer=` (import + real matmul op) | separate `initializer=` callback | Hung on the SUBMITTED task's real fit |
| 5 | `ProcessPoolExecutor`, `initializer=` (import + real matmul + tiny real `.fit()`) | separate `initializer=` callback | Hung on the initializer's OWN tiny fit |
| 6 | `ProcessPoolExecutor`, no `initializer=`, lazy warm-up inside task | task defined in driver's own `__main__` | **Clean, 4.2s cold / 0.7s warm (2nd call)** |
| 7 | `ProcessPoolExecutor`, no `initializer=`, lazy warm-up inside task | task lazily imported from a **separate real module** | Hung |
| 8 | `ml.models.sf_garch_lstm.SFGarchLSTMModel` (the real, unmodified production call chain) | `cnn_lstm_worker.py` (separate real module) | Hung |
| 9 | bare `multiprocessing.Process`, target lazily imports a **separate real module** | separate real module | Hung |
| 10 | `subprocess.Popen([sys.executable, worker_script.py])` — the worker script itself is `__main__` | worker script's own top-level `import tensorflow` | **Clean, 3.8s, repeatable** |

The single variable that separates every "clean" row from every "hung" row:
**whether TensorFlow gets imported by code that is genuinely running as the
process's own `__main__`/entry script, versus code resolved as a separate
module** — whether that resolution happens via `ProcessPoolExecutor`'s
`initializer=`, via implicit unpickling of a function reference, or via an
explicit lazy `import` statement inside a task. This holds regardless of
`ProcessPoolExecutor` vs. bare `Process`, regardless of whether a warm-up op
runs and regardless of when. Row 10 — a genuine, separate OS process
launched with `subprocess.Popen`, with no `multiprocessing`/pickle machinery
involved at all, and the worker file itself as `__main__` — is the only
configuration verified safe under the real training shape across repeated
trials, including two sequential calls reusing the same warm process (row 6,
second call).

**Honest bottom line on mechanism:** the evidence pins down the *what*
precisely and reproducibly; it does not fully explain the *why*. A plausible
but unverified hypothesis: `multiprocessing.spawn`'s `prepare()` re-executes
the parent's `__main__` module via `runpy.run_path(..., run_name="__mp_main__")`
— a different code path than a normal `import` statement processed by
`importlib`'s own per-module locking machinery — and TensorFlow's native
initialization may depend on state that differs between the two (e.g.
whether Python's import machinery considers itself "inside an import" at
the moment TF's C++ layer spins up its own threads). This was not verified
at the CPython-internals level; it is offered as a plausible mechanism, not
a confirmed one. The fix below does not depend on the mechanism being
correctly understood — it is derived entirely from the empirical dividing
line in the table above.

### The fix

`cnn_lstm_process_pool.py` no longer uses `multiprocessing`/`ProcessPoolExecutor`
at all. Workers are launched with `subprocess.Popen([sys.executable, "cnn_lstm_worker.py"])`
— a genuine OS process where `cnn_lstm_worker.py` itself is `__main__`,
matching row 10 exactly. `cnn_lstm_worker.py` gained a persistent job loop
(`_run_worker_loop`, guarded by `if __name__ == "__main__":`) that reads
`(func_name, args)` jobs from stdin and writes `(ok, result_or_exception)`
responses to stdout, both pickle-framed (`pickle.dump`/`pickle.load` on a
shared stream naturally delimit a sequence of objects — no extra
length-prefixing needed); dispatch is a fixed table (`_DISPATCHABLE`) of
functions already defined directly in that file, resolved via a plain dict
lookup — the worker never performs a fresh cross-module import to resolve a
job, closing off row 7/9's failure mode structurally, not just empirically.

`cnn_lstm_process_pool.py`'s `_WorkerPool`/`_PopenWorker` classes replace
`ProcessPoolExecutor` end to end: a bounded `queue.Queue` of persistent
workers (preserving the "pay TensorFlow's import cost once per worker, not
once per ticker" property Round 5 introduced), a background reader thread
per call for timeout support (`Future.result(timeout=)`'s replacement, since
raw pipes have no built-in deadline), and an explicit healthy-vs-broken
split: a normal exception raised BY the submitted function (e.g. a bad
input) leaves the worker in the pool for reuse, while a timeout or a
pipe/process failure kills the worker outright and replaces it — a timed-out
job may still be running and could write a stale response later, which
would otherwise be misattributed to the next job sent to that same worker.
`get_pool`/`reset_pool`/`run_in_subprocess`'s public signatures are
unchanged, so `forecasting_engine.py` and `ml/models/sf_garch_lstm.py`
needed zero changes at their call sites — only what runs underneath moved.

### Test suite changes

- `tests/test_cnn_lstm_process_pool.py` rewritten for the new mechanics:
  pool/worker-lifecycle tests now assert against `_WorkerPool`/`_PopenWorker`
  (real `subprocess.Popen` objects, real PIDs) instead of
  `ProcessPoolExecutor` internals (`_mp_context`, `_initializer`). New tests
  cover the healthy-vs-broken worker split directly (a normal exception
  keeps the same worker PID across calls; a timeout replaces it with a new
  PID and the pool stays usable afterward) and persistent-worker reuse (PID
  unchanged across repeated calls).
  Three trivial, TensorFlow-free helper functions
  (`cnn_lstm_worker._test_add`/`_test_sleep_and_return`/`_test_raise_value_error`)
  were added to `cnn_lstm_worker.py` itself — not the test file — specifically
  because the worker's dispatch table can only safely resolve functions
  already defined in its own `__main__` namespace; a cross-module import
  inside the worker, even for a harmless test helper, would reintroduce this
  round's own failure mode as a standing footgun for any future test author.
- **New**: `TestRealTensorFlowThroughThePool` in that same file — the
  regression coverage this whole round exists to add. Two tests run a real
  `fit_predict_cnn_lstm`/`fit_predict_or_infer_lstm` call through the real
  persistent pool with real TensorFlow, bounded to a 60s timeout, so a
  regression here fails fast in CI instead of silently eating a 5-minute
  `CNN_LSTM_SUBPROCESS_TIMEOUT_SECONDS` window per occurrence (or hanging
  the suite outright, as originally reported).
- `tests/test_cnn_lstm_worker.py`'s TensorFlow mock setup needed no
  structural changes — it already exercises the three public functions
  in-process against a mocked `tensorflow`, which the worker's job-loop
  wrapper sits entirely outside of.

### Verification

- `tests/test_phase5_models.py::test_sf_garch_lstm_smoke` — the originally
  hanging test — now completes in ~6s, confirmed clean across 4 repeated
  runs (no hang, no flakiness observed).
- `tests/test_cnn_lstm_process_pool.py` (14 tests, including the two new
  real-TensorFlow-through-the-real-pool tests) — all passing.
- `tests/test_cnn_lstm_worker.py`, `tests/test_cnn_lstm_isolation_dispatch.py`,
  `tests/test_cnn_lstm_import_order.py`, `tests/test_forecast_model_persistence.py`,
  `tests/test_forecasting_engine.py`, `tests/test_forecasting_improvements.py`,
  `tests/test_forecasting_lookahead.py`, `tests/test_gui_env_io_cnn_lstm_keys.py`,
  `tests/test_quantitative_models.py`, `tests/test_forecast_tracker.py`,
  `tests/test_bert_lla_lookahead.py`, `tests/test_scripts_bootstrap.py` — all
  passing (271 passed, 1 skipped).
- Full repo-wide `pytest -q -p no:randomly -m "not network"` re-run — see the
  introducing PR for the final pass count.

### What this doesn't change

The Round 1 Abseil ODR collision (pyarrow/pandas vs. TensorFlow) is
unaffected by this round either way — it was never the mechanism here, and
Round 7's fix for it (subprocess isolation being the default) is preserved,
just re-implemented on top of `subprocess.Popen` instead of
`multiprocessing`. `CNN_LSTM_SUBPROCESS_TIMEOUT_SECONDS` remains the backstop
for any *other*, still-undiscovered failure mode: a hung worker under the
new implementation still degrades to the zero-result sentinel (CONSTRAINT #6)
after the configured timeout rather than hanging forever, exactly as before.
This round was not able to verify the CNN-LSTM forecaster's *production*
entry points (`main.py`/`main_orchestrator.py`/`pipeline/production_steps.py`)
against real market data end-to-end the way Round 6 did — this sandboxed
dev/CI environment has no live-market network access — so that re-verification,
while expected to pass given the mechanism-agnostic nature of the fix
(the worker script itself did not change its TF-facing API or architecture,
only how it is launched and communicated with), is an honest gap left to a
live-environment operator to confirm, matching this doc's existing
convention of not claiming a verification that wasn't actually performed.

## 2026-11-22: guards conditional on isolation being off

The guarded `import tensorflow` in `main_orchestrator.py`,
`pipeline/production_steps.py` and `forecasting_engine.py` (Fix 2, Round 5,
plus the Round 3 reorder) used to run on every import. With
`CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED=True` (the default since Round 7) the
parent process never runs a TensorFlow op, so that import only cost startup
time and memory: `python -X importtime -c "import desktop.daemon_runtime"`
measured ~5.4–6.0 s, ~4.6 s of it TensorFlow/Keras.

What changed:

- Each guard reads `settings.settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED`
  first and imports TensorFlow only when it is `False`. `settings` imports no
  pandas/pyarrow (checked with `-X importtime`), so with isolation off the
  TF-before-pandas order is unchanged. If the setting can't be read, the guard
  imports TensorFlow as before.
- `forecasting_engine.py` with isolation on sets `TENSORFLOW_AVAILABLE` from
  `importlib.util.find_spec("tensorflow")` without importing it, and leaves
  `tf`/`Sequential`/`Conv1D`/`LSTM`/`Dense`/`MaxPooling1D` as `None`.
- The isolated dispatch no longer imports `cnn_lstm_worker` in the parent just
  to pass a function (that module imports TensorFlow at its top). Only the
  function's `__name__` crosses to the worker, so `forecasting_engine` passes a
  small named reference (`_WorkerFunctionRef`) instead.
- `ml/models/sf_garch_lstm.py` (fitted by the metrics API, after pandas) had
  the same parent-side `from cnn_lstm_worker import fit_predict_or_infer_lstm`
  and so loaded TensorFlow there. It now passes the name as a string
  (`_LSTM_WORKER_FUNC`); `cnn_lstm_process_pool.run_in_subprocess` accepts a
  function or its name. Pinned by
  `tests/test_tensorflow_lazy_import.py::test_sf_garch_lstm_does_not_import_tensorflow_in_the_caller`.
- The value at import time decides. The flag is not a `BOOTSTRAP_KEYS` member,
  so the runtime-flags store can turn it off on a running daemon. If TensorFlow
  was skipped at import, it is **not** imported late, because pandas is already
  loaded and that is the deadlock order. CNN-LSTM keeps using the subprocess,
  one WARNING says a restart is needed, and after a restart the guards import
  TensorFlow first again. `docs/settings_liveness.json` now lists the flag as
  `restart_required` because of the module-level read.

Measured after the change: ~2.9–3.3 s for the same `import desktop.daemon_runtime`,
with `tensorflow` absent from `sys.modules`. `tests/test_tensorflow_lazy_import.py`
covers both directions in a fresh interpreter (isolation on: no `tensorflow`
after `import main_orchestrator`; isolation off: `tensorflow` imported before
`pandas`/`pyarrow`, marked `slow`), plus the runtime-flip fallback.

Not changed: `ml/models/sf_garch_lstm.py` still does
`from cnn_lstm_worker import fit_predict_or_infer_lstm` in the parent when it
runs, which loads TensorFlow into that process on first use (it runs no TF op
there).

## What was ruled out

- SQLite/WAL lock contention with the concurrently-running orchestrator daemon (WAL
  readers don't block on writers; the DB read had already completed before the hang).
- An import-time hang (all native libraries were confirmed already loaded via `lsof`
  before the hang began).
- Thread-pool oversubscription in the ordinary sense (`TF_NUM_INTEROP/INTRAOP_THREADS=1`,
  `OMP_NUM_THREADS=1` — no change).
- The new-vs-legacy Keras engine as the sole cause (`TF_USE_LEGACY_KERAS=1` + `tf-keras`
  — no change; though note this doesn't fully rule out Keras 3 as *a* contributing
  factor, only that reverting it alone isn't sufficient).
- TensorFlow eager execution in isolation as the sole cause (Attempt 4 — no hang).
- Mere co-loading of PyArrow as the sole trigger (Attempt 5 — no hang; the confirmed
  Abseil ODR collision may still be a contributing factor once other pieces are
  present, but presence alone isn't sufficient).
- The real Conv1D/LSTM model architecture and `.fit()` training call as the sole
  cause, independent of the rest of `forecasting_engine.py`'s import graph
  (Attempt 6 — no hang on synthetic data with the exact real architecture; **note,
  Round 3**: this was later understood to be because Attempt 6, like 4 and 5, never
  achieved a true PyArrow-absent baseline — TensorFlow itself transitively loads
  PyArrow's native libraries in this dependency set — see Attempt 12).
- The real AAPL data path / `HistoricalStore` / the live database as a required
  ingredient (Round 3, Attempt 7c — the deadlock reproduces on pure synthetic data
  through the real `forecasting_engine.py` import graph, with a stack trace matching
  Attempt 1 exactly).
- `numba`/`pandas_ta_classic`, `arch`/GARCH, and SQLAlchemy/`HistoricalStore` as
  *necessary* ingredients (Round 3, Attempts 8-10 — none of these were imported
  anywhere in the reproducing scripts; `statsmodels` + `sklearn` + `pandas`, or even
  `pandas` alone, combined with a real TF `.fit()` call, is sufficient).
- Mere *presence* of PyArrow's native libraries being mapped into the process as
  sufficient on its own (Round 3, Attempt 12 — TensorFlow itself transitively loads
  them and it still doesn't hang; the load-bearing factor is *which library's
  Python-level module init ran first*, not merely whether PyArrow's `.dylib` is
  mapped — see Attempts 9-13).

## Related

- [Issue #381](https://github.com/kevinmarko/Stockpy/issues/381) — the tracking
  ticket for this deadlock; this doc is the full technical record it links to.
- [PR #377](https://github.com/kevinmarko/Stockpy/pull/377) — shipped the safe tooling
  half (idempotent `setup.sh`, `requirements-optional.txt`) and deferred this deadlock.
- [PR #380](https://github.com/kevinmarko/Stockpy/pull/380) — the original writeup
  (Attempt 1, the confirmed native stack trace, the `nm`-verified Abseil ODR
  collision).
- [PR #386](https://github.com/kevinmarko/Stockpy/pull/386) — Attempts 4-6, the
  discriminator experiments that (in hindsight, per Round 3) never achieved a true
  PyArrow-absent baseline.
- [PR #387](https://github.com/kevinmarko/Stockpy/pull/387) — the Round 3 import-order fix to
  `forecasting_engine.py`. Merged, real and harmless, but per Round 4 below,
  **insufficient on its own** — does not protect the actual production entry points.
- [PR #388](https://github.com/kevinmarko/Stockpy/pull/388) — Round 3's docs writeup
  (superseded in part by Round 4's correction above).
- `forecasting_engine.py`'s `TENSORFLOW_AVAILABLE` guard (now the very first
  executable import block in the file, before `pandas`/`prophet`/`statsmodels`) and
  `run_cnn_lstm_forecast` (~line 610) — the code path this blocks/blocked.
- `pipeline/production_steps.py`, `main_orchestrator.py`, `main.py` — the real
  entry points that import `pandas` before `forecasting_engine`; Round 5 added a
  guarded `import tensorflow` before each one's own `pandas` import (Fix 2, defense
  in depth) on top of the process-isolation fix (Fix 1).
- `cnn_lstm_worker.py`, `cnn_lstm_process_pool.py` (Round 5, rewritten Round 8)
  — the isolated fit/predict worker and its persistent pool manager.
  Deliberately repo-root modules, not inside `forecasting/` (see Round 5, Fix 1,
  for why `forecasting/__init__.py` makes that package unsafe for this). As of
  Round 8, workers are launched with `subprocess.Popen` (worker script itself
  as `__main__`) rather than `multiprocessing`'s "spawn" — see Round 8 for why.
- `ml/models/sf_garch_lstm.py::SFGarchLSTMModel` (Phase 5, not yet wired into
  any production caller) — the second consumer of `cnn_lstm_process_pool.py`
  whose test (`tests/test_phase5_models.py::test_sf_garch_lstm_smoke`)
  surfaced Round 8's deadlock.
- `settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED` (default `True` as of Round
  7, 2026-07-31) / `CNN_LSTM_PROCESS_POOL_WORKERS` / `CNN_LSTM_SUBPROCESS_TIMEOUT_SECONDS`
  (Round 5) — the flags controlling the process-isolation fix.
- `forecasting/forecast_tracker.py` — the skill tracker CNN-LSTM feeds; check
  `pending_count`/`completed_count` there to confirm real forecasts are
  flowing post-Round-7.
- Round 6 (2026-07-27) — the real-data, real-`.venv` verification Round 5's
  status line asked for; confirmed the live daemon's entry points were
  protected by Fix 2, and that protection was convention (an easy-to-omit
  import order), not something enforced by tests or tooling -- the gap Round 7
  closes by making Fix 1 (isolation) the default instead.
- [PR #439](https://github.com/kevinmarko/Stockpy/pull/439) — a static
  AST-based test (`tests/test_cnn_lstm_import_order.py`) that fails the build
  if `main.py`/`main_orchestrator.py`/`pipeline/production_steps.py` ever
  reorder `pandas` before `tensorflow` again. Kept as defense-in-depth for the
  `CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED=False` opt-out path after Round 7 --
  it only ever covered those three files, which is exactly why Round 7 didn't
  stop there.
- Round 7 (2026-07-31) — flips `CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED`'s
  default to `True`, closing the "any future entry point" gap Round 6 left
  open. See `tests/test_cnn_lstm_isolation_dispatch.py` for the updated
  default-behavior tests and `tests/test_forecasting_lookahead.py` /
  `tests/test_forecast_model_persistence.py` for the pinned-legacy-path fixture
  this required.
- Round 8 (2026-08-04) — finds and fixes a second, distinct deadlock inside
  the Round 5-7 isolation mechanism itself (unrelated to the Abseil ODR
  collision), replacing `multiprocessing` with `subprocess.Popen` as the
  worker-launch mechanism. See `tests/test_cnn_lstm_process_pool.py`'s
  `TestRealTensorFlowThroughThePool` for the regression coverage this round
  added (no prior test exercised a real TensorFlow op through the real
  persistent pool) and `cnn_lstm_worker.py`'s `_run_worker_loop`/
  `_DISPATCHABLE` for the new job protocol.
