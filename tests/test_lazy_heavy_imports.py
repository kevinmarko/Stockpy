"""Pins for the function-local imports of ``vectorbt``, ``yfinance`` and sklearn's
``MinMaxScaler``, and for the lazily imported ``prophet`` (2026-11 test-infrastructure
follow-up).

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

``prophet`` (with ``cmdstanpy``, ~0.6 s per importer) is lazy in ``forecasting_engine``
too, with a third way to go wrong: the fit site must look ``Prophet`` up through the
module global, because tests patch ``forecasting_engine.Prophet`` with a fake and a
function-local ``from prophet import Prophet`` would silently shadow it. A present but
broken install must stay an honest NaN triple with one WARNING, never a value.
``TestRunProphetForecastLazyProphet`` pins all three.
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
# forecasting_engine: prophet
# --------------------------------------------------------------------------------------
def _prophet_history(n: int = 60) -> pd.Series:
    rng = np.random.default_rng(3)
    idx = pd.bdate_range("2026-01-02", periods=n)
    return pd.Series(100.0 + np.cumsum(rng.normal(0.0, 1.0, n)), index=idx)


class _FakeProphet:
    """Stand-in for ``prophet.Prophet`` with a recognisable forecast."""

    instances: list = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.fit_rows = None
        _FakeProphet.instances.append(self)

    def fit(self, df):
        self.fit_rows = len(df)
        return self

    def make_future_dataframe(self, periods, freq="D"):
        return pd.DataFrame({"ds": pd.bdate_range("2026-06-01", periods=periods)})

    def predict(self, future):
        n = len(future)
        return pd.DataFrame({"yhat": [123.0] * n, "yhat_lower": [120.0] * n, "yhat_upper": [126.0] * n})


def _unbind_prophet(monkeypatch, fe) -> None:
    """Remove a bound ``Prophet`` global for this test only. The ``setitem`` records
    whether it was bound, so teardown leaves the module exactly as it was found
    (``delitem`` alone records nothing for an absent key)."""
    monkeypatch.setitem(fe.__dict__, "Prophet", None)
    monkeypatch.delitem(fe.__dict__, "Prophet")


class TestRunProphetForecastLazyProphet:
    def test_availability_is_a_real_module_global_without_importing_prophet(self):
        import forecasting_engine as fe

        assert isinstance(fe.__dict__["PROPHET_AVAILABLE"], bool)
        with pytest.raises(AttributeError, match="has no attribute 'NoSuchName'"):
            fe.NoSuchName  # noqa: B018 - __getattr__ handles only "Prophet"

    def test_a_patched_fake_prophet_is_the_class_the_fit_uses(self, monkeypatch):
        import forecasting_engine as fe

        monkeypatch.setattr(fe, "PROPHET_AVAILABLE", True)
        monkeypatch.setattr(fe, "Prophet", _FakeProphet, raising=False)
        monkeypatch.setattr(_FakeProphet, "instances", [])
        history = _prophet_history()

        result = fe.ForecastingEngine().run_prophet_forecast(history, 30)

        assert result == (123.0, 120.0, 126.0)
        assert len(_FakeProphet.instances) == 1
        fake = _FakeProphet.instances[0]
        assert fake.kwargs == {
            "daily_seasonality": False, "weekly_seasonality": True, "yearly_seasonality": False,
        }
        assert fake.fit_rows == len(history)

    def test_real_prophet_is_imported_on_first_use_and_bound(self, monkeypatch):
        prophet = pytest.importorskip("prophet")
        import forecasting_engine as fe

        monkeypatch.setattr(fe, "PROPHET_AVAILABLE", True)
        monkeypatch.setattr(fe, "_PROPHET_IMPORT_ERROR", None)
        _unbind_prophet(monkeypatch, fe)

        assert fe.Prophet is prophet.Prophet  # module __getattr__ -> lazy import
        assert fe.__dict__["Prophet"] is prophet.Prophet  # bound: later lookups are plain globals

        _unbind_prophet(monkeypatch, fe)
        yhat, lower, upper = fe.ForecastingEngine().run_prophet_forecast(_prophet_history(), 5)
        assert all(np.isfinite(v) for v in (yhat, lower, upper))
        assert lower <= yhat <= upper
        assert fe.__dict__["Prophet"] is prophet.Prophet

    def test_a_broken_install_is_a_nan_triple_and_one_warning(self, monkeypatch, caplog):
        import forecasting_engine as fe

        monkeypatch.setitem(sys.modules, "prophet", None)  # installed, but the import raises
        monkeypatch.setattr(fe, "PROPHET_AVAILABLE", True)
        monkeypatch.setattr(fe, "_PROPHET_IMPORT_ERROR", None)
        _unbind_prophet(monkeypatch, fe)
        engine = fe.ForecastingEngine()

        with caplog.at_level("DEBUG", logger="ForecastingEngine"):
            first = engine.run_prophet_forecast(_prophet_history(), 30)
            second = engine.run_prophet_forecast(_prophet_history(), 30)

        for triple in (first, second):
            assert len(triple) == 3 and all(np.isnan(v) for v in triple), triple
        warnings = [
            r for r in caplog.records if r.name == "ForecastingEngine" and r.levelname == "WARNING"
        ]
        assert len(warnings) == 1, [r.getMessage() for r in warnings]
        assert "failed to import" in warnings[0].getMessage()
        assert isinstance(fe._PROPHET_IMPORT_ERROR, ImportError)
        assert "Prophet" not in fe.__dict__
        # Attribute access fails as AttributeError, so monkeypatch.setattr(..., raising=False)
        # and getattr(..., default) still work on a machine without a usable prophet.
        assert getattr(fe, "Prophet", None) is None

    def test_an_uninstalled_prophet_never_attempts_the_import(self, monkeypatch, caplog):
        import forecasting_engine as fe

        monkeypatch.setitem(sys.modules, "prophet", None)
        monkeypatch.setattr(fe, "PROPHET_AVAILABLE", False)
        monkeypatch.setattr(fe, "_PROPHET_IMPORT_ERROR", None)
        _unbind_prophet(monkeypatch, fe)

        with caplog.at_level("DEBUG", logger="ForecastingEngine"):
            triple = fe.ForecastingEngine().run_prophet_forecast(_prophet_history(), 30)
            assert getattr(fe, "Prophet", None) is None

        assert all(np.isnan(v) for v in triple)
        assert fe._PROPHET_IMPORT_ERROR is None  # nothing tried, nothing cached
        assert not [r for r in caplog.records if r.levelname == "WARNING"]


# --------------------------------------------------------------------------------------
# The import really is lazy (fresh interpreter, so nothing else pre-loaded it)
# --------------------------------------------------------------------------------------
def test_importing_the_engines_does_not_load_heavy_optional_libraries():
    child = textwrap.dedent(
        """
        import json, sys
        sys.path.insert(0, sys.argv[1])
        import data_engine, forecasting_engine, simulation_engine  # noqa: F401
        heavy = ("vectorbt", "yfinance", "sklearn", "prophet", "cmdstanpy")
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
