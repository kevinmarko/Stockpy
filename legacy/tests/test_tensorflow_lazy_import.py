"""TensorFlow is imported eagerly only when CNN-LSTM isolation is off.

The guarded ``import tensorflow`` in ``main_orchestrator.py``,
``pipeline/production_steps.py`` and ``forecasting_engine.py`` exists to load
TensorFlow before pandas/pyarrow (docs/known_issues/cnn_lstm_tf_deadlock.md).
With ``CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED`` on (the default), every TF op
runs in the ``cnn_lstm_worker.py`` subprocess, so the parent must not pay the
~4.6 s import. These tests pin both directions in a fresh interpreter (the
test process's own ``sys.modules`` already holds whatever other tests
imported), plus the runtime-flip fallback: isolation turned off after an
isolated import keeps using the subprocess instead of importing TF late.
"""

from __future__ import annotations

import ast
import importlib.machinery
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd
import pytest

import forecasting_engine
from forecasting_engine import ForecastingEngine

REPO_ROOT = Path(__file__).resolve().parent.parent
_CHILD_TIMEOUT_SECONDS = 300


def _run_child(code: str, isolation: str) -> dict:
    env = dict(os.environ)
    env["CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED"] = isolation
    env.setdefault("OMP_NUM_THREADS", "1")
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=_CHILD_TIMEOUT_SECONDS,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    marker = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT=")]
    assert marker, f"child printed no result; stdout={proc.stdout[-2000:]!r}"
    return json.loads(marker[-1][len("RESULT="):])


_ISOLATED_CHILD = """
import json, sys, importlib.util
import main_orchestrator
import pipeline.production_steps
import forecasting_engine
print("RESULT=" + json.dumps({
    "tf_loaded": "tensorflow" in sys.modules,
    "worker_loaded": "cnn_lstm_worker" in sys.modules,
    "tf_available": forecasting_engine.TENSORFLOW_AVAILABLE,
    "tf_installed": importlib.util.find_spec("tensorflow") is not None,
    "tf_name_is_none": forecasting_engine.tf is None,
}))
"""


def test_isolation_on_main_orchestrator_does_not_import_tensorflow():
    result = _run_child(_ISOLATED_CHILD, "true")
    assert result["tf_loaded"] is False
    assert result["worker_loaded"] is False
    assert result["tf_name_is_none"] is True
    # The subprocess path still needs to know TF exists.
    assert result["tf_available"] is result["tf_installed"]


_EAGER_CHILD = """
import json, sys, importlib.machinery

tf_installed = importlib.machinery.PathFinder.find_spec("tensorflow") is not None
order = []

class _Recorder:
    def find_spec(self, name, path=None, target=None):
        top = name.split(".")[0]
        if top not in order:
            order.append(top)
        return None

sys.meta_path.insert(0, _Recorder())
import main_orchestrator
import forecasting_engine
print("RESULT=" + json.dumps({
    "order": order,
    "tf_installed": tf_installed,
    "tf_loaded": "tensorflow" in sys.modules,
    "tf_available": forecasting_engine.TENSORFLOW_AVAILABLE,
    "tf_name_is_none": forecasting_engine.tf is None,
}))
"""


def _tensorflow_installed_on_disk() -> bool:
    """Whether a FRESH interpreter (the child) can import TensorFlow.

    Not ``importlib.util.find_spec``: that returns
    ``sys.modules["tensorflow"].__spec__`` when the module is already there,
    and test modules collected earlier in this process
    (``tests/test_forecasting_lookahead.py``, ``tests/test_lstm_attention_worker.py``)
    plant a stub ``tensorflow`` with a real ``ModuleSpec`` at import time. In
    the slow ``-n auto`` step every worker collects those files, so the old
    check said "installed" and the child, which has no stub, imported nothing.
    ``PathFinder`` searches ``sys.path`` only, as the child's import does.
    """
    return importlib.machinery.PathFinder.find_spec("tensorflow") is not None


@pytest.mark.slow
@pytest.mark.skipif(
    not _tensorflow_installed_on_disk(),
    reason="TensorFlow not installed: the eager guard is a no-op",
)
def test_isolation_off_guard_imports_tensorflow_before_pandas():
    result = _run_child(_EAGER_CHILD, "false")
    assert result["tf_installed"] is True, (
        "the skip condition said TensorFlow is installed but the child "
        "interpreter cannot find it (sys.path/sys.executable mismatch?)"
    )
    order = result["order"]
    assert result["tf_loaded"] is True
    assert result["tf_available"] is True
    assert result["tf_name_is_none"] is False
    assert "tensorflow" in order
    for risky in ("pandas", "pyarrow"):
        if risky in order:
            assert order.index("tensorflow") < order.index(risky), order


# ---------------------------------------------------------------------------
# Runtime flip: isolation on at import, off later.
# ---------------------------------------------------------------------------


@pytest.fixture
def _reset_late_tf_warning(monkeypatch):
    monkeypatch.setattr(forecasting_engine, "_LATE_TF_WARNING_LOGGED", False)


class TestResolveCnnLstmIsolation:
    def test_isolation_on_stays_on(self, monkeypatch, _reset_late_tf_warning):
        monkeypatch.setattr(forecasting_engine, "tf", None)
        assert forecasting_engine._resolve_cnn_lstm_isolation(True) is True

    def test_isolation_off_with_tf_loaded_runs_in_process(self, monkeypatch, _reset_late_tf_warning):
        monkeypatch.setattr(forecasting_engine, "tf", mock.MagicMock())
        assert forecasting_engine._resolve_cnn_lstm_isolation(False) is False

    def test_isolation_off_without_tf_stays_isolated_and_warns_once(
        self, monkeypatch, caplog, _reset_late_tf_warning
    ):
        monkeypatch.setattr(forecasting_engine, "tf", None)
        with caplog.at_level(logging.WARNING, logger="ForecastingEngine"):
            assert forecasting_engine._resolve_cnn_lstm_isolation(False) is True
            assert forecasting_engine._resolve_cnn_lstm_isolation(False) is True
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "restart" in warnings[0].getMessage()


def _bars_df(n: int, seed: int = 0) -> pd.DataFrame:
    rng = np.random.RandomState(seed)
    dates = pd.date_range("2023-01-01", periods=n, freq="B")
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.015, n)))
    return pd.DataFrame(
        {"Open": close, "High": close * 1.01, "Low": close * 0.99,
         "Close": close, "Volume": [10000.0] * n},
        index=dates,
    )


def test_flip_off_after_isolated_import_dispatches_to_subprocess(monkeypatch, _reset_late_tf_warning):
    """Isolation off but TF never loaded here: the fit goes to the worker,
    the in-process Keras names are never touched."""
    monkeypatch.setattr(forecasting_engine, "TENSORFLOW_AVAILABLE", True)
    monkeypatch.setattr(forecasting_engine, "tf", None)
    monkeypatch.setattr(
        forecasting_engine, "Sequential",
        mock.Mock(side_effect=AssertionError("in-process path must not run")),
    )
    fake_result = {"pred_scaled": [0.5, 0.5, 0.5, 0.5], "saved": False}
    with mock.patch("settings.settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED", False), \
         mock.patch("cnn_lstm_process_pool.run_in_subprocess", return_value=fake_result) as run:
        result = ForecastingEngine().run_cnn_lstm_forecast(_bars_df(340), horizons=(10, 30, 60, 90))
    run.assert_called_once()
    assert run.call_args[0][0].__name__ == "fit_predict_cnn_lstm"
    assert set(result) == {10, 30, 60, 90}
    assert all(np.isfinite(v) for v in result.values())


def test_worker_function_refs_name_dispatchable_worker_functions():
    """The parent names worker functions without importing cnn_lstm_worker
    (that would load TF here); each name must exist in the worker's
    dispatch table."""
    tree = ast.parse((REPO_ROOT / "cnn_lstm_worker.py").read_text())
    dispatchable: set = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "_DISPATCHABLE" for t in node.targets
        ):
            dispatchable = {k.value for k in node.value.keys}
    assert dispatchable, "cnn_lstm_worker._DISPATCHABLE not found"
    for ref in (forecasting_engine._FIT_PREDICT_CNN_LSTM, forecasting_engine._LOAD_PREDICT_CNN_LSTM):
        assert ref.__name__ in dispatchable
        with pytest.raises(RuntimeError):
            ref()


def _dispatchable_names() -> set:
    tree = ast.parse((REPO_ROOT / "cnn_lstm_worker.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "_DISPATCHABLE" for t in node.targets
        ):
            return {k.value for k in node.value.keys}
    return set()


def test_sf_garch_lstm_worker_name_is_dispatchable():
    from ml.models import sf_garch_lstm

    assert sf_garch_lstm._LSTM_WORKER_FUNC in _dispatchable_names()


def test_run_in_subprocess_accepts_a_function_name():
    import cnn_lstm_process_pool

    pool = mock.Mock()
    pool.call.return_value = "ok"
    with mock.patch.object(cnn_lstm_process_pool, "get_pool", return_value=pool):
        assert cnn_lstm_process_pool.run_in_subprocess("fit_predict_or_infer_lstm", (1,), 5.0, 1) == "ok"
    pool.call.assert_called_once_with("fit_predict_or_infer_lstm", (1,), 5.0)


_SF_GARCH_CHILD = """
import json, sys
from unittest import mock
import numpy as np, pandas as pd
import cnn_lstm_process_pool
from ml.models.sf_garch_lstm import SFGarchLSTMModel

calls = []
def _fake(func, args, timeout_seconds, max_workers):
    calls.append(func)
    if args[0] is not None:
        return {"weights": [np.zeros(1)], "predictions": np.zeros(len(args[2]))}
    return {"predictions": np.zeros(len(args[2]))}

rng = np.random.default_rng(0)
X = pd.DataFrame(rng.normal(size=(80, 3)), columns=["a", "b", "c"])
y = pd.Series(rng.normal(size=80))
with mock.patch.object(cnn_lstm_process_pool, "run_in_subprocess", _fake):
    m = SFGarchLSTMModel().fit(X, y)
    m.predict(X)
print("RESULT=" + json.dumps({
    "calls": calls,
    "worker_imported": "cnn_lstm_worker" in sys.modules,
    "tf_imported": "tensorflow" in sys.modules,
}))
"""


def test_sf_garch_lstm_does_not_import_tensorflow_in_the_caller():
    """The metrics API fits SFGarchLSTMModel after pandas; the LSTM runs in
    the worker subprocess, so this process must not load TensorFlow."""
    out = _run_child(_SF_GARCH_CHILD, "true")
    assert out["calls"] == ["fit_predict_or_infer_lstm", "fit_predict_or_infer_lstm"]
    assert out["worker_imported"] is False
    assert out["tf_imported"] is False
