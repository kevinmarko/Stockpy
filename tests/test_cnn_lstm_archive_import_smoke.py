"""tests/test_cnn_lstm_archive_import_smoke.py

CNN-LSTM archive (PR B, 2026-12) closer. ``cnn_lstm_worker.py``,
``cnn_lstm_process_pool.py`` and ``ml/models/sf_garch_lstm.py`` were ``git mv``'d
to ``legacy/``, and the CNN-LSTM pipeline in ``forecasting_engine.py`` moved to
``legacy/forecasting/cnn_lstm_forecaster.py``, together with the TensorFlow import
guards (``forecasting_engine``, ``main_orchestrator``, ``pipeline.production_steps``).

This proves the promise the archive rests on, modeled on
``tests/test_forecasting_f4_archive_import_smoke.py``: with ``tensorflow`` and the
archived modules' OLD dotted paths blocked (``sys.modules[name] = None`` makes an
import raise ``ImportError``), every entry point imports in a fresh subprocess, and
the engine still produces a forecast. It also pins that none of the old paths is
importable (the physical move happened), that the archived files exist under
``legacy/``, and that no active source file imports ``tensorflow`` or an archived
module (an AST scan, so a comment or a string cannot trip it).

A fresh subprocess keeps a poisoned ``sys.modules`` from leaking into the session.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import textwrap
from pathlib import Path

from tests._repo_walk import iter_repo_files

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

_ARCHIVED_DOTTED_MODULES = [
    "cnn_lstm_worker",
    "cnn_lstm_process_pool",
    "ml.models.sf_garch_lstm",
]

_BLOCKED_EXTRA = [
    "tensorflow",
    "tensorflow.keras",
    "tensorflow.keras.models",
    "tensorflow.keras.layers",
    "tensorflow.keras.callbacks",
]

_ARCHIVED_FILES = [
    "legacy/cnn_lstm_worker.py",
    "legacy/cnn_lstm_process_pool.py",
    "legacy/ml/models/sf_garch_lstm.py",
    "legacy/forecasting/cnn_lstm_forecaster.py",
]

_ENTRY_POINTS = [
    "main_orchestrator",
    "desktop.orchestrator_daemon",
    "desktop.daemon_runtime",
    "api.control_api",
    "api.pilots_api",
    "api.data_api",
    "api.metrics_api",
    "investyo_mcp_server",
    "pipeline.production_steps",
    "forecasting_engine",
    "forecasting.forecast_tracker",
    "forecasting.model_persistence",
    "engine.advisory",
    "ml.models.bond_bert",
    "ml.models.garch_midas",
    "ml.models.emoji_sentiment",
    "scripts.clean_forecast_ledger",
    "scripts.forecast_skill_report",
]


def _run(script: str, timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=timeout,
        env={**os.environ, "NO_VENV_REEXEC": "1"},
    )


def test_archive_lists_match_expected():
    """Guard for the lists above: a 4th module moved into (or one moved back out
    of) the archive must update them, not silently under-cover the checks below."""
    assert len(_ARCHIVED_DOTTED_MODULES) == 3
    assert len(set(_ARCHIVED_DOTTED_MODULES)) == 3
    assert len(set(_ENTRY_POINTS)) == len(_ENTRY_POINTS)


def test_archived_files_live_under_legacy():
    missing = [p for p in _ARCHIVED_FILES if not (REPO_ROOT / p).is_file()]
    assert not missing, f"archived files missing from legacy/: {missing}"
    stale = [p for p in ("cnn_lstm_worker.py", "cnn_lstm_process_pool.py", "ml/models/sf_garch_lstm.py")
             if (REPO_ROOT / p).exists()]
    assert not stale, f"archived files still at their pre-archive path: {stale}"


def test_entry_points_import_cleanly_with_tensorflow_and_archived_modules_blocked():
    """Blocks tensorflow and every archived module's old dotted path, then imports
    each entry point in one fresh subprocess. A failure prints which entry point
    failed and its real traceback, not a bare exit code."""
    script = textwrap.dedent(
        f"""
        import sys

        for _name in {_ARCHIVED_DOTTED_MODULES + _BLOCKED_EXTRA!r}:
            sys.modules[_name] = None

        failures = []
        for _entry in {_ENTRY_POINTS!r}:
            try:
                __import__(_entry)
            except Exception as exc:  # noqa: BLE001 -- report every failure, not just the first
                import traceback
                failures.append(_entry + ": " + "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))

        if failures:
            print("IMPORT_SMOKE_FAILURES:", file=sys.stderr)
            for f in failures:
                print(f, file=sys.stderr)
            sys.exit(1)
        print("IMPORT_SMOKE_OK")
        """
    )
    result = _run(script, timeout=240)
    assert result.returncode == 0, (
        "one or more entry points failed to import with tensorflow and the archived "
        f"CNN-LSTM modules blocked:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )
    assert "IMPORT_SMOKE_OK" in result.stdout


def test_a_forecast_runs_with_tensorflow_and_archived_modules_blocked():
    """Not only importable: ``generate_forecast`` produces real forecasts, with no
    ``cnn_lstm`` entry, while nothing from the archive can be imported."""
    script = textwrap.dedent(
        f"""
        import sys

        for _name in {_ARCHIVED_DOTTED_MODULES + _BLOCKED_EXTRA!r}:
            sys.modules[_name] = None

        import math
        import numpy as np
        import pandas as pd
        import forecasting_engine
        from forecasting_engine import ForecastingEngine

        forecasting_engine.PROPHET_AVAILABLE = False
        rng = np.random.RandomState(1)
        idx = pd.date_range("2024-01-01", periods=260, freq="B")
        close = pd.Series(50.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.015, 260))), index=idx)
        out = ForecastingEngine().generate_forecast(
            pd.Series({{"Symbol": "AAPL", "sector": "Unknown"}}), float(close.iloc[-1]),
            history_series=close,
            precomputed_garch_term_structure={{10: 0.3, 30: 0.3, 60: 0.3, 90: 0.3}},
        )
        for h in (10, 30, 60, 90):
            assert math.isfinite(out["Forecast_%d" % h]) and out["Forecast_%d" % h] > 0, h
        assert not any("cnn" in k.lower() for k in out), [k for k in out if "cnn" in k.lower()]
        assert "tensorflow" not in [m for m, v in sys.modules.items() if v is not None]
        print("FORECAST_OK")
        """
    )
    result = _run(script, timeout=240)
    assert result.returncode == 0, f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    assert "FORECAST_OK" in result.stdout


def test_no_archived_module_is_importable_from_its_old_path():
    """Belt and suspenders for the blocked-import test: each archived module is
    genuinely not importable from its pre-archive dotted path (as opposed to
    merely blocked by this file's own ``sys.modules`` trick)."""
    script = textwrap.dedent(
        f"""
        import importlib
        import sys

        still_importable = []
        for _name in {_ARCHIVED_DOTTED_MODULES!r}:
            try:
                importlib.import_module(_name)
                still_importable.append(_name)
            except Exception:
                pass

        if still_importable:
            print("STILL_IMPORTABLE:", still_importable, file=sys.stderr)
            sys.exit(1)
        print("ARCHIVE_MOVE_CONFIRMED")
        """
    )
    result = _run(script, timeout=120)
    assert result.returncode == 0, (
        "archived modules are still importable from their pre-archive path "
        f"(expected all to have moved to legacy/):\n{result.stderr}"
    )
    assert "ARCHIVE_MOVE_CONFIRMED" in result.stdout


def _imported_top_names(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            yield node.lineno, node.module
            # ``from ml.models import sf_garch_lstm`` names the module in the alias,
            # not in ``node.module``: yield the joined name too.
            for alias in node.names:
                yield node.lineno, f"{node.module}.{alias.name}"
        elif (
            isinstance(node, ast.Call)
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and (
                (isinstance(node.func, ast.Attribute) and node.func.attr == "import_module")
                or (isinstance(node.func, ast.Name) and node.func.id in {"import_module", "__import__"})
            )
        ):
            # importlib.import_module("cnn_lstm_worker") / __import__("...")
            yield node.lineno, node.args[0].value


@pytest.mark.repo_guard
def test_no_active_source_imports_tensorflow_or_an_archived_module():
    """AST scan of every active ``.py`` file (legacy/, tests/ fixtures that only
    name the modules in strings, agent worktrees and vendored trees excluded by
    ``iter_repo_files`` or the skip list below). A real import of ``tensorflow`` or
    of an archived module fails here, wherever it hides (function bodies too)."""
    skip_dirs = {"legacy", "node_modules", ".venv", "venv", "webapp"}
    forbidden_roots = ("tensorflow", "cnn_lstm_worker", "cnn_lstm_process_pool")
    # The pre-archive paths and the new legacy/ homes: active code must not wire
    # the archived stack back in under either name.
    forbidden_exact = (
        "ml.models.sf_garch_lstm",
        "legacy.cnn_lstm_worker",
        "legacy.cnn_lstm_process_pool",
        "legacy.ml.models.sf_garch_lstm",
        "legacy.forecasting.cnn_lstm_forecaster",
    )
    offenders = []
    for path in iter_repo_files("*.py", REPO_ROOT):
        rel = path.relative_to(REPO_ROOT)
        if rel.parts[0] in skip_dirs or rel.parts[0] == ".claude":
            continue
        if rel.as_posix() == "tests/test_cnn_lstm_archive_import_smoke.py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for lineno, name in _imported_top_names(tree):
            root = name.split(".")[0]
            if root in forbidden_roots or any(
                name == f or name.startswith(f + ".") for f in forbidden_exact
            ):
                offenders.append(f"{rel}:{lineno} imports {name}")
    assert not offenders, "active code imports the archived CNN-LSTM stack: " + "; ".join(offenders)


def test_scan_sees_every_import_form_it_must_forbid():
    """The AST scan is only as good as the names it extracts: prove a
    from-import of the module, a legacy/ path and an import_module string all
    surface as the full dotted name the forbidden list matches."""
    code = textwrap.dedent(
        """
        from ml.models import sf_garch_lstm
        import legacy.forecasting.cnn_lstm_forecaster
        from legacy import cnn_lstm_worker
        import importlib
        def lazy():
            importlib.import_module("cnn_lstm_process_pool")
        """
    )
    names = {name for _, name in _imported_top_names(ast.parse(code))}
    assert "ml.models.sf_garch_lstm" in names
    assert "legacy.forecasting.cnn_lstm_forecaster" in names
    assert "legacy.cnn_lstm_worker" in names
    assert "cnn_lstm_process_pool" in names
