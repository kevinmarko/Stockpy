"""Pins for the function-local imports of ``vectorbt``, ``yfinance`` and sklearn's
``MinMaxScaler`` (2026-11 test-infrastructure follow-up).

Why: ``simulation_engine``, ``data_engine`` and ``forecasting_engine`` used to import
these at module top, which cost ~2 s of CPU per importer (vectorbt drags numba, IPython
and plotly) and ~0.2 s each for yfinance and sklearn. They are now imported inside the
only function that uses them. A lazy import has two ways to go wrong silently, and
nothing else in the suite exercised either:

* the import is not resolved where the name is used (a ``NameError`` that a broad
  ``except Exception`` turns into an empty result -- ``DataEngine.fetch_options_chain``
  swallows errors into ``[]`` / ``None``, so a broken import looked like "no options");
* a module-level import creeps back and the startup cost returns, unnoticed.

So: behavior tests for ``fetch_options_chain``, ``optimize_strategy_vectorbt`` and
``ForecastingEngine.fit_scalers_on_train`` (dead code today, but it is the lookahead-safe
scaler helper and had no test at all), plus one fresh-interpreter test that the import
really is lazy.
"""
from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------------------
# data_engine: yfinance
# --------------------------------------------------------------------------------------
class TestFetchOptionsChainLazyYfinance:
    @staticmethod
    def _engine():
        from data_engine import DataEngine

        # The method touches no instance state; skip the provider wiring in __init__.
        return DataEngine.__new__(DataEngine)

    def test_expirations_come_from_the_lazily_imported_yfinance(self, monkeypatch):
        ticker = MagicMock()
        ticker.options = ("2026-12-18", "2027-01-15")
        factory = MagicMock(return_value=ticker)
        monkeypatch.setattr("yfinance.Ticker", factory)

        assert self._engine().fetch_options_chain("SPY") == ["2026-12-18", "2027-01-15"]
        factory.assert_called_once_with("SPY")

    def test_a_chain_is_returned_for_an_expiration(self, monkeypatch):
        sentinel = object()
        ticker = MagicMock()
        ticker.option_chain.return_value = sentinel
        monkeypatch.setattr("yfinance.Ticker", MagicMock(return_value=ticker))

        assert self._engine().fetch_options_chain("SPY", "2026-12-18") is sentinel
        ticker.option_chain.assert_called_once_with("2026-12-18")

    def test_a_provider_failure_still_degrades_to_the_documented_empty_results(self, monkeypatch):
        def _boom(*_a, **_k):
            raise RuntimeError("yahoo down")

        monkeypatch.setattr("yfinance.Ticker", _boom)
        engine = self._engine()
        assert engine.fetch_options_chain("SPY") == []
        assert engine.fetch_options_chain("SPY", "2026-12-18") is None


# --------------------------------------------------------------------------------------
# simulation_engine: vectorbt
# --------------------------------------------------------------------------------------
def test_missing_vectorbt_raises_import_error_instead_of_returning_a_result(monkeypatch, caplog):
    """The import is resolved before any broad ``except``: a missing vectorbt must
    surface as an ImportError (the caller decides), never look like a result."""
    import simulation_engine as sim

    monkeypatch.setitem(sys.modules, "vectorbt", None)  # forces ImportError on import
    prices = pd.Series(
        100.0 + np.arange(300, dtype=float), index=pd.bdate_range("2023-01-02", periods=300)
    )
    with caplog.at_level("WARNING", logger="Simulation_Engine"):
        with pytest.raises(ImportError):
            sim.optimize_strategy_vectorbt(prices)
    assert any("vectorbt not installed" in r.getMessage() for r in caplog.records)


# --------------------------------------------------------------------------------------
# forecasting_engine: MinMaxScaler
# --------------------------------------------------------------------------------------
class TestFitScalersOnTrainLazySklearn:
    def test_scalers_are_fit_on_the_training_span_only(self):
        from forecasting_engine import ForecastingEngine

        n, reserve = 12, 4
        frame = pd.DataFrame(
            {"Close": np.arange(1.0, n + 1.0), "feat": np.arange(10.0, 10.0 + n)}
        )
        # A huge value in the RESERVED tail: a scaler that saw it would have a huge max.
        frame.loc[frame.index[-reserve:], ["Close", "feat"]] = 1e9

        scaler_x, scaler_y, train_df = ForecastingEngine.fit_scalers_on_train(
            frame, ["feat"], reserve
        )

        assert len(train_df) == n - reserve
        assert scaler_x.data_max_[0] == pytest.approx(10.0 + (n - reserve) - 1)
        assert scaler_y.data_max_[0] == pytest.approx(float(n - reserve))
        assert scaler_x.data_min_[0] == pytest.approx(10.0)

    def test_degenerate_reserve_is_rejected_before_any_import_or_fit(self):
        from forecasting_engine import ForecastingEngine

        frame = pd.DataFrame({"Close": [1.0, 2.0, 3.0], "feat": [1.0, 2.0, 3.0]})
        with pytest.raises(ValueError):
            ForecastingEngine.fit_scalers_on_train(frame, ["feat"], 0)
        with pytest.raises(ValueError):
            ForecastingEngine.fit_scalers_on_train(frame, ["feat"], 3)


# --------------------------------------------------------------------------------------
# The import really is lazy (fresh interpreter, so nothing else pre-loaded it)
# --------------------------------------------------------------------------------------
def test_importing_the_engines_does_not_load_vectorbt_yfinance_or_sklearn():
    child = textwrap.dedent(
        """
        import json, sys
        sys.path.insert(0, sys.argv[1])
        import data_engine, forecasting_engine, simulation_engine  # noqa: F401
        heavy = ("vectorbt", "yfinance", "sklearn")
        print("RESULT" + json.dumps({m: (m in sys.modules) for m in heavy}))
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", child, str(REPO_ROOT)],
        capture_output=True, text=True, timeout=240, cwd=str(REPO_ROOT),
    )
    line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT")), None)
    assert line is not None, proc.stderr[-2000:]
    loaded = json.loads(line[len("RESULT"):])
    assert loaded == {m: False for m in loaded}, (
        f"a heavy module is imported at engine import time again: {loaded}"
    )
