# `make local-ci` red on `main`: a wall-clock test fixture, a `sys.modules` TensorFlow stub and a leaked settings override (2026-11)

**Status: fixed (test-only, 2026-11-23).** No product code changed. Three unrelated
failures kept `scripts/local_ci.py --profile pr` red on `main`. All three came from the
tests and the test harness, not from `execution/`, `sizing/` or `forecasting_engine.py`.

## 1. `tests/test_strategy_forward_test.py`: order tests failed outside market hours

**Symptom** (from b4f943e, first seen with #1286): `test_run_trades_each_measured_sleeve_once_per_session`
(`assert traded == {...}` got `set()`) and `test_one_failing_sleeve_does_not_stop_the_others`
(`0 >= 2`). Running the file alone gave `2 failed, 39 passed, 1 skipped`.

**Root cause: a wall-clock dependency.** The fixture used `NOW = datetime.now(timezone.utc)`.
`run_forward_tests(..., market_open=lambda _n: True)` skips only the runner's *own*
session check. Every intent then goes through `PreTradeRiskGate.market_hours_check`,
which judges `RiskContext.timestamp`, which is that same real `now`. Outside
09:30–16:00 ET on a trading day, every order was rejected before it reached the broker:

```
PRE-TRADE GATE [market_hours]: market closed: 08:06 ET is outside RTH (09:30–16:00 ET)
```

Proof (with `time-machine` faking the process clock):

| Code | Faked wall clock | Result |
|---|---|---|
| b4f943e | 2026-11-24 03:00 UTC (night) | 2 failed, 30 passed |
| b4f943e | 2026-11-23 15:00 UTC (in RTH) | 32 passed |
| main + this fix | night, Thanksgiving 11-26, Sat 11-28, 2026-12-15, 2027-03-01, real clock | 51 passed each |

**Fix.** #1296 (12f9ae5) had already pinned `NOW` to Mon 2026-11-23 10:00 ET, frozen
`data.paper_account_store.datetime` (the ledger's order stamps, which the
once-per-session check reads), and also set `RISK_GATE_ENFORCE_MARKET_HOURS=False`.
That last override hid whether the pinning alone was enough, and it contradicted the
docstring of `test_risk_gate_market_hours_still_blocks_sleeve_orders` ("the fixture
... does not turn the gate's hours check off"). The fixture now sets it to `True` (the
default, pinned so an operator `.env` can't change it), so the order tests run the real
gate check against the pinned clock. The table above shows this is clock-free.

Other `datetime.now()` calls on the path don't affect the result:
`execution/order_manager.py:401/494` only stamp returned result objects
(reconciliation report, dry-run `OrderResult`), not the ledger.

## 2. `tests/test_tensorflow_lazy_import.py`: the eager-guard test ran without TensorFlow

**Symptom:** `test_isolation_off_guard_imports_tensorflow_before_pandas` failed
(`assert result["tf_loaded"] is True`) only in the slow step
(`pytest -m "slow and not network" -n auto`). Run alone it was skipped
("TensorFlow not installed"). TensorFlow is in `requirements-optional.txt` only.

**Root cause: a stub module in `sys.modules`, not xdist itself.**
`tests/test_forecasting_lookahead.py` and `tests/test_lstm_attention_worker.py` put a fake
`tensorflow` module into `sys.modules` at import time, with a real `ModuleSpec`, and
never remove it. The skip condition was `importlib.util.find_spec("tensorflow") is None`.
`find_spec` returns `sys.modules["tensorflow"].__spec__` when the module is already
there, so once either stub module had been imported it said "installed". The test
then ran a fresh child interpreter. The child has no stub and no real TensorFlow, so it
imported nothing.

It showed up only in the slow step because `-m slow` deselects tests *after* importing
every test module, and each xdist worker collects the whole tree. A single-file run
never imports the stub modules. You can reproduce it without xdist:

```bash
pytest tests/test_forecasting_lookahead.py tests/test_tensorflow_lazy_import.py -m "slow and not network"
# before: 1 failed   after: 1 skipped
```

**Fix.** The skip condition now uses `importlib.machinery.PathFinder.find_spec`. It
searches `sys.path` only, which is what the child's import does, and ignores
`sys.modules` and `meta_path`. The child also reports `tf_installed`, and the test
asserts it first. If the two ever disagree again (for example a `sys.executable`/`sys.path`
mismatch), the failure says so instead of showing a bare `False is True`.

**Follow-up, fixed:** the stub-installing modules (three, counting
`tests/test_cnn_lstm_worker.py`, not two) still leaked the fake `tensorflow` into every
later test module in the same worker. They now scope it to their own tests:
[`tensorflow_test_stub_leak_2026_11.md`](tensorflow_test_stub_leak_2026_11.md). The
`PathFinder` skip condition stays, because it is the right question for a child interpreter.

## 3. `tests/test_kelly_no_history.py`: a settings override leaked from `tests/test_daemon_runtime.py`

Found by the first `local_ci.py --profile pr` run of this fix (the offline step);
it was not in the original report.

**Symptom:** `test_kelly_enabled_once_history_sufficient` failed only in the full
`-n auto` offline step (`isclose(0.12, 0.10)`) and passed alone.

**Root cause.** `runtime_flags.apply_overrides`, reached through
`OrchestratorDaemon.maybe_refresh_settings` and the `/settings/*` endpoints, writes
stored overrides onto the process-wide `settings` singleton. The root conftest's
`_isolate_runtime_flags_store_in_tests` redirects the store *file*, but nothing restored
the *values* it applied. Several `tests/test_daemon_runtime.py` tests apply
`KELLY_FRACTION=0.6` (e.g. `TestMaybeRefreshSettingsAppliesChanges::test_first_check_with_a_real_store_applies_it`)
without a `monkeypatch.setattr(settings, "KELLY_FRACTION", ...)` guard, and the value
stayed 0.6 for the rest of the worker. Production Kelly reads `settings.KELLY_FRACTION`
while the test's expected value hard-codes 0.5. Below the cap, fractional Kelly scales
linearly, so the result was exactly 1.2× too large. To reproduce:

```bash
pytest tests/test_daemon_runtime.py tests/test_kelly_no_history.py   # before: 1 failed
```

**Fix.** A root `conftest.py` autouse fixture, `_restore_live_settings_fields_after_each_test`,
snapshots every model field of the singleton (`__dict__`) before each test and puts back
any that changed. Module, class and session fixtures are set up first, so their values
are part of the snapshot and survive. Regression test:
`tests/test_settings_singleton_isolation.py`. It is mutation-checked: with the fixture
disabled, its second test fails.
