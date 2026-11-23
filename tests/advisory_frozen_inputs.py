"""
tests/advisory_frozen_inputs.py -- frozen advisory inputs for the daemon gates
==============================================================================

Shared, non-collected helper (no ``test_`` prefix). It holds the frozen-input
harness that ``tests/test_run_once_advisory_golden.py`` introduced for
``main.run_once()`` (archived to ``legacy/tests/`` with ``main.py`` in shrink
step 5.5), rewired to the daemon's seams, so the daemon tests
(``test_daemon_advisory_shadow_equivalence.py``,
``test_daemon_agentic_queue_primary.py``, ``test_daemon_advisory_reuse_diff.py``)
keep running on the same inputs and against the same committed goldens in
``tests/fixtures/run_once_advisory_golden/``.

What is real and what is frozen
-------------------------------
Every input helper in ``pipeline.advisory_inputs`` runs for real (universe
build, macro DTO build, bars and fundamentals pre-fetch, realized-vol map,
cross-sectional/multifactor pre-compute, CoVaR, excursion), and so does
``engine.advisory.evaluate()``. Only the sources of data are frozen:

  * account snapshot   -- a fixed ``AccountSnapshot`` (``_snapshot()``; the
                          daemon side patches ``main_orchestrator.fetch_account_snapshot``)
  * market provider    -- a fake with seeded, fixed-date bars, fixed quotes and
                          fixed fundamentals (``pipeline.advisory_inputs.get_provider``
                          and ``data.market_data.get_provider``)
  * universe inputs    -- ``WATCHLIST`` setting, a real ``watchlist.txt`` in a
                          tmp CWD, a real ``scan_candidates.json`` in a tmp
                          ``OUTPUT_DIR``, retention via
                          ``data.broker_fills_store.recently_closed_symbols``
  * macro              -- fake ``DataEngine``/``MacroEngine`` classes patched at
                          their defining modules (``get_macro_engine`` imports
                          them lazily), so the real ``build_macro_dto`` runs
  * forecast           -- a fake ForecastingEngine returning a fixed 30-day
                          multiple per symbol
  * GARCH parameters   -- GJR-GARCH evaluated at fixed parameters
                          (``_frozen_arch_model``); the real estimator code runs,
                          only arch's platform-dependent optimizer is skipped
  * models             -- no LGBM ranker, no meta-labelers
  * trade history      -- a tmp-file TransactionsStore holding one closed MSFT trade
  * ``now``            -- fixed for the queue writers; bars carry fixed dates
  * concurrency        -- ``ADVISORY_MAX_CONCURRENCY=1``
  * network            -- ``socket.connect`` raises

The goldens were captured from ``main.run_once()`` + ``_run_cycle`` on
``origin/main`` @ df72833d; the step 5.2/5.3 gates proved the daemon writes the
same bytes, so they now pin the daemon path directly.
"""
from __future__ import annotations

import json
import math
import socket
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
import pytest

GOLDEN_DIR = Path(__file__).parent / "fixtures" / "run_once_advisory_golden"
_REC_GOLDEN = GOLDEN_DIR / "recommendations.golden"
_SOURCE_GOLDEN = GOLDEN_DIR / "advisory_source.golden"
_QUEUE_GOLDEN = GOLDEN_DIR / "execution_queue.golden"

_NOW = datetime(2026, 7, 17, 15, 0, tzinfo=timezone.utc)  # Fri 11:00 ET, inside RTH
_N_BARS = 320  # > 252 + 22 + 1, so the 12-1m cross-sectional pass has data

# symbol -> (start price, daily drift, daily vol, seed)
_PATHS: Dict[str, tuple] = {
    "AAPL": (150.0, 0.0012, 0.012, 1),
    "MSFT": (300.0, 0.0006, 0.010, 2),
    "KO": (62.0, -0.0010, 0.008, 3),
    "NVDA": (90.0, 0.0025, 0.020, 4),
    "JNJ": (160.0, 0.0001, 0.007, 5),
    "XOM": (100.0, 0.0018, 0.013, 6),
    "INTC": (40.0, -0.0015, 0.018, 7),
    "SPY": (450.0, 0.0005, 0.009, 8),
}

# symbol -> 30-day forecast as a multiple of the current price
_FORECAST_MULT: Dict[str, float] = {
    "AAPL": 1.06,
    "MSFT": 1.00,
    "KO": 0.93,
    "NVDA": 1.08,
    "JNJ": 1.01,
    "XOM": 1.05,
    "INTC": 0.95,
}

_FUNDAMENTALS: Dict[str, Dict[str, Any]] = {
    "AAPL": {"sector": "Technology", "trailingPE": 28.0, "priceToBook": 40.0,
             "returnOnEquity": 1.5, "operatingMargins": 0.30, "grossMargins": 0.44,
             "marketCap": 2.8e12, "dividendYield": 0.005, "debtToEquity": 150.0},
    "MSFT": {"sector": "Technology", "trailingPE": 33.0, "priceToBook": 12.0,
             "returnOnEquity": 0.38, "operatingMargins": 0.42, "grossMargins": 0.69,
             "marketCap": 3.0e12, "dividendYield": 0.008, "debtToEquity": 40.0},
    "KO": {"sector": "Consumer Defensive", "trailingPE": 24.0, "priceToBook": 10.0,
           "returnOnEquity": 0.40, "operatingMargins": 0.29, "grossMargins": 0.60,
           "marketCap": 2.6e11, "dividendYield": 0.031, "debtToEquity": 160.0},
    "NVDA": {"sector": "Technology", "trailingPE": 60.0, "priceToBook": 50.0,
             "returnOnEquity": 0.9, "operatingMargins": 0.55, "grossMargins": 0.72,
             "marketCap": 2.2e12, "dividendYield": 0.0003, "debtToEquity": 20.0},
    "JNJ": {"sector": "Healthcare", "trailingPE": 15.0, "priceToBook": 5.5,
            "returnOnEquity": 0.22, "operatingMargins": 0.25, "grossMargins": 0.68,
            "marketCap": 3.8e11, "dividendYield": 0.030, "debtToEquity": 45.0},
    "XOM": {"sector": "Energy", "trailingPE": 12.0, "priceToBook": 2.0,
            "returnOnEquity": 0.18, "operatingMargins": 0.15, "grossMargins": 0.30,
            "marketCap": 4.5e11, "dividendYield": 0.033, "debtToEquity": 20.0},
    "INTC": {"sector": "Technology", "trailingPE": 90.0, "priceToBook": 0.9,
             "returnOnEquity": -0.02, "operatingMargins": -0.05, "grossMargins": 0.40,
             "marketCap": 1.7e11, "dividendYield": 0.0, "debtToEquity": 50.0},
}


def _bars(symbol: str) -> pd.DataFrame:
    start, drift, vol, seed = _PATHS[symbol]
    rng = np.random.default_rng(seed)
    rets = rng.normal(drift, vol, _N_BARS)
    close = start * np.exp(np.cumsum(rets))
    idx = pd.bdate_range(end="2026-07-16", periods=_N_BARS)
    return pd.DataFrame(
        {
            "Open": close * 0.998,
            "High": close * 1.006,
            "Low": close * 0.994,
            "Close": close,
            "Volume": np.full(_N_BARS, 1_000_000.0),
        },
        index=idx,
    )


_BARS: Dict[str, pd.DataFrame] = {s: _bars(s) for s in _PATHS}


class _FakeMarket:
    """Deterministic stand-in for data.market_data.MarketDataProvider."""

    def get_latest_quote(self, symbol: str):
        from data.market_data import Quote

        price = float(_BARS[symbol]["Close"].iloc[-1])
        return Quote(symbol=symbol, price=price, bid=price - 0.01, ask=price + 0.01,
                     timestamp=_NOW, is_stale=False, source="golden")

    def get_intraday_bars(self, symbol: str, lookback_days: int = 252) -> pd.DataFrame:
        return _BARS[symbol].copy()

    def get_fundamentals(self, symbol: str) -> Dict[str, Any]:
        raw = dict(_FUNDAMENTALS.get(symbol, {}))
        if raw:
            raw["currentPrice"] = float(_BARS[symbol]["Close"].iloc[-1])
            raw["shortName"] = symbol
        return raw


class _FakeForecastingEngine:
    def generate_forecast(self, row, current_price, **_kw) -> Dict[str, Any]:
        mult = _FORECAST_MULT[str(row["Symbol"])]
        return {"Forecast_30": current_price * mult, "Forecast_30_Is_Fallback": False}


class _FakeDataEngine:
    last_macro_raw_fabricated_keys = frozenset()

    def __init__(self, *_a, **_kw) -> None:
        pass

    def fetch_macro_raw(self) -> Dict[str, float]:
        return {"T10Y2Y": 0.42, "BAMLH0A0HYM2": 3.1, "UNRATE": 4.0, "VIXCLS": 16.5}

    def fetch_technical_raw(self, symbols: List[str]) -> Dict[str, pd.DataFrame]:
        return {s: _BARS[s].copy() for s in symbols if s in _BARS}


class _FakeMacroEngine:
    def __init__(self, data_engine=None, **_kw) -> None:
        self.data_engine = data_engine

    def compute_hmm_risk_on_probability(self, spy_df, **_kw):
        assert spy_df is not None and len(spy_df) == _N_BARS
        return {"risk_on_probability": 0.72, "regime_state_label": "bull"}

    def _calculate_sahm_rule_detailed(self):
        return (0.10, False)


def _position(symbol: str, qty: float, avg_cost: float, divs: float = 0.0):
    from data.robinhood_portfolio import PortfolioPosition

    price = float(_BARS[symbol]["Close"].iloc[-1])
    mv = qty * price
    pl = mv - qty * avg_cost
    return PortfolioPosition(
        symbol=symbol, quantity=qty, average_cost=avg_cost, current_price=price,
        market_value=mv, unrealized_pl=pl, unrealized_pl_pct=pl / (qty * avg_cost) * 100.0,
        dividends_received=divs, name=symbol,
    )


def _snapshot():
    from data.robinhood_portfolio import AccountSnapshot

    aapl_cost = float(_BARS["AAPL"]["Close"].iloc[-1]) * 0.80   # held at a gain
    msft_cost = float(_BARS["MSFT"]["Close"].iloc[-1]) * 0.95
    ko_cost = float(_BARS["KO"]["Close"].iloc[-1]) * 1.25       # held at a loss
    return AccountSnapshot(
        positions={
            "AAPL": _position("AAPL", 20.0, aapl_cost),
            "MSFT": _position("MSFT", 8.0, msft_cost, divs=40.0),
            "KO": _position("KO", 60.0, ko_cost, divs=300.0),
        },
        buying_power=25_000.0,
        total_equity=100_000.0,
        total_dividends=340.0,
        fetched_at=_NOW,
    )


# GJR-GARCH(1,1)-t evaluated at FIXED parameters instead of fitted ones.
#
# The fit was the one unfrozen input. The bars are seeded i.i.d. returns with
# no volatility clustering, so the likelihood is nearly flat: JNJ fit
# alpha = gamma = 0, beta = 0.9955, where omega and beta trade off along a
# ridge, and arch's optimizer stopped at a different point on each platform.
# JNJ garch_vol was 0.1127 on Linux and 0.1048 on the operator's Mac (7.5%,
# beyond any honest tolerance), so the golden failed wherever it was not
# regenerated. Every symbol fit "successfully" (convergence_flag 0); the data
# simply cannot identify the parameters.
#
# Freezing the parameters keeps the real estimator code: sanitizing, the x100
# scaling, the variance recursion, the multi-horizon forecast, the
# term-structure sum and the [2%, 300%] bounds all still run. Only the optimizer
# is skipped. omega is set so the unconditional variance equals the sample
# variance, so each symbol's long-run vol is its own realized vol. The fit
# itself is tested in tests/test_volatility_garch.py.
_FROZEN_GARCH_SHAPE = {"alpha[1]": 0.05, "gamma[1]": 0.10, "beta[1]": 0.85, "nu": 8.0}


def _frozen_arch_model(y, *args, **kwargs):
    from arch import arch_model as _real_arch_model

    model = _real_arch_model(y, *args, **kwargs)
    shape = _FROZEN_GARCH_SHAPE
    persistence = shape["alpha[1]"] + shape["beta[1]"] + 0.5 * shape["gamma[1]"]
    params = [float(y.mean()), float(y.var()) * (1.0 - persistence),
              shape["alpha[1]"], shape["gamma[1]"], shape["beta[1]"], shape["nu"]]
    model.fit = lambda *a, **kw: model.fix(params)
    return model


def _install_frozen_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Freeze every input source (see the module docstring) and return the
    tmp ``OUTPUT_DIR``. The account snapshot is NOT patched here: the daemon
    side takes it from ``main_orchestrator.fetch_account_snapshot`` (see
    ``tests/test_daemon_advisory_shadow_equivalence.py::_run_daemon_fetch``)."""
    import data.broker_fills_store as bfs
    import data.market_data as md
    import engine.advisory as adv
    import execution.kill_switch as ks
    import ml.lgbm_ranker as lgbm
    import ml.meta_bootstrap as meta_boot
    import pipeline.advisory_inputs as ai
    from settings import settings
    from transactions_store import TransactionsStore

    # ── network off ──────────────────────────────────────────────────────────
    def _no_network(*_a, **_kw):
        raise OSError("network disabled in the frozen advisory inputs")

    monkeypatch.setattr(socket.socket, "connect", _no_network)
    monkeypatch.setattr(socket, "create_connection", _no_network)

    # ── settings ─────────────────────────────────────────────────────────────
    out = tmp_path / "output"
    out.mkdir()
    for key, val in {
        "OUTPUT_DIR": out,
        "ADVISORY_MAX_CONCURRENCY": 1,
        "HISTORICAL_STORE_ENABLED": False,
        "FRED_API_KEY": "golden-dummy-key",
        "WATCHLIST": "NVDA",
        "DEFAULT_TICKERS": ["SPY"],
        "CLOSED_POSITION_RETENTION_DAYS": 180,
        "CLOSED_POSITION_RETENTION_MAX_SYMBOLS": 25,
        "SYMBOL_RATING_AUTO_DROP_ENABLED": False,
        "SYMBOL_RATING_ENABLED": False,
        "FMP_API_KEY": "",
        "FMP_NEWS_ENABLED": False,
        "ROBINHOOD_EXECUTION_MODE": "review",
        "ROBINHOOD_MAX_NOTIONAL_PER_ORDER": 0.0,
    }.items():
        monkeypatch.setattr(settings, key, val, raising=False)
    monkeypatch.setattr(ks, "KILL_SWITCH_FILE", tmp_path / "KILL_SWITCH")
    monkeypatch.setattr(ks, "SOFT_HALT_FILE", tmp_path / "SOFT_HALT")

    # ── universe inputs ──────────────────────────────────────────────────────
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    (cwd / "watchlist.txt").write_text("# golden\nJNJ\n", encoding="utf-8")
    monkeypatch.chdir(cwd)
    (out / "scan_candidates.json").write_text(json.dumps({
        "generated_at": "2026-07-17T12:00:00+00:00",
        "candidates": [{"symbol": "XOM", "action": "BUY", "conviction": 0.7,
                        "scan_name": "golden", "scan_reason": "fixture"}],
    }), encoding="utf-8")
    monkeypatch.setattr(bfs, "recently_closed_symbols", lambda **_kw: ["INTC", "AAPL"])

    # ── data sources ─────────────────────────────────────────────────────────
    market = _FakeMarket()
    monkeypatch.setattr(ai, "get_provider", lambda: market)
    monkeypatch.setattr(md, "get_provider", lambda: market)
    # Import the modules that copy these names (``from macro_engine import
    # MacroEngine`` at their top) BEFORE patching. Imported for the first time
    # inside the patched window, they kept the fake for the rest of the
    # process: monkeypatch restores ``macro_engine.MacroEngine``, not a copy
    # bound elsewhere, so a later test's EngineContext.build got a
    # _FakeMacroEngine (no _hmm_detector).
    import desktop.daemon_runtime  # noqa: F401
    import main_orchestrator  # noqa: F401
    monkeypatch.setattr("data_engine.DataEngine", _FakeDataEngine)
    monkeypatch.setattr("macro_engine.MacroEngine", _FakeMacroEngine)
    # A per-test cache, restored by monkeypatch, so the _FakeMacroEngine this
    # test caches never outlives it.
    monkeypatch.setattr(ai, "_MACRO_ENGINE_CACHE", {})
    monkeypatch.setattr(adv, "_get_forecasting_engine", lambda: _FakeForecastingEngine())
    monkeypatch.setattr("volatility.garch.arch_model", _frozen_arch_model)
    # A tmp FILE database, not ``sqlite:///:memory:``: SQLAlchemy gives each
    # thread its own connection to an in-memory SQLite DB, so a daemon step
    # run through AsyncPipelineRunner's to_thread would see an empty store.
    store = TransactionsStore(f"sqlite:///{tmp_path / 'golden_trades.db'}")
    # One closed MSFT round trip, so the excursion (MFE/MAE/Edge Ratio/
    # Realized Slippage) pre-compute has a real hold window to measure.
    _msft = _BARS["MSFT"]["Close"]
    _tid = store.record_trade("MSFT", "long", datetime(2026, 4, 1),
                              float(_msft.loc["2026-04-01"]), 5.0, strategy="golden")
    store.close_trade(_tid, datetime(2026, 5, 15), float(_msft.loc["2026-05-15"]))
    monkeypatch.setattr(adv, "_get_transactions_store", lambda: store)
    # The frozen trade is tagged "golden"; since 2026-11-23 only allowlisted
    # model strategies count as Kelly / Edge Ratio evidence
    # (execution/model_trade_policy.py). Allowlist it so the goldens keep
    # pinning the same 1-of-30 cold-start scale-in they always did.
    monkeypatch.setattr(settings, "MODEL_TRADE_STRATEGIES", ["main_pipeline", "golden"], raising=False)

    def _no_model():
        raise FileNotFoundError("no LGBM model in the frozen advisory inputs")

    monkeypatch.setattr(lgbm.LGBMCrossSectionalRanker, "load_latest", staticmethod(_no_model))
    monkeypatch.setattr(meta_boot, "bootstrap_meta_registry", lambda *a, **kw: None)
    return out


def _recommendation_dicts(recommendations) -> List[Dict[str, Any]]:
    return [
        {
            "symbol": r.symbol,
            "action": r.action,
            "conviction": r.conviction,
            "suggested_position_pct": r.suggested_position_pct,
            "suggested_exit_pct": r.suggested_exit_pct,
            "rationale": r.rationale,
            # key_indicators carries what the moved pre-compute produced for
            # this symbol (xsec_12_1m/xsec_momentum_rank, the multifactor
            # z-scores, covar_proxy, the excursion fields) alongside the
            # technicals, so the golden pins the input builders' output
            # directly, not only through its effect on action/conviction.
            "key_indicators": r.key_indicators,
        }
        for r in recommendations
    ]


def _recommendation_bytes(recommendations) -> bytes:
    recs = _recommendation_dicts(recommendations)
    return (json.dumps(recs, indent=2, sort_keys=True) + "\n").encode("utf-8")


# Exact comparison. Until 2026-11-20 the GARCH vol and the values computed
# from it (Kelly weights, the vol-scaled timeseries_momentum contribution) got
# a 1% relative tolerance, because arch's optimizer landed on different points
# per platform. That was not enough: on the flat JNJ likelihood the platforms
# disagreed by 7.5%. The GARCH parameters are now frozen (_frozen_arch_model),
# so every value is plain arithmetic on the frozen bars and the files must
# match byte for byte, as they did before GARCH reached the queue context.


def _first_json_difference(got: Any, want: Any, path: str = "$") -> Optional[str]:
    """Path and values of the first difference, or None (NaN equals NaN)."""
    if isinstance(want, dict):
        if not isinstance(got, dict) or list(got) != list(want):
            return f"{path}: keys {list(got) if isinstance(got, dict) else got!r} != {list(want)}"
        for key in want:
            found = _first_json_difference(got[key], want[key], f"{path}.{key}")
            if found:
                return found
        return None
    if isinstance(want, list):
        if not isinstance(got, list) or len(got) != len(want):
            return f"{path}: {got!r} != {want!r}"
        for i, (g, w) in enumerate(zip(got, want)):
            found = _first_json_difference(g, w, f"{path}[{i}]")
            if found:
                return found
        return None
    if (isinstance(got, float) and isinstance(want, float)
            and math.isnan(got) and math.isnan(want)):
        return None
    return None if got == want else f"{path}: got {got!r}, golden {want!r}"


def _assert_bytes_match(actual: bytes, expected: bytes, what: str) -> None:
    if actual == expected:
        return
    try:
        detail = _first_json_difference(json.loads(actual), json.loads(expected))
    except ValueError:
        detail = None
    raise AssertionError(
        f"{what} differs from the committed golden: "
        f"{detail or 'same JSON, different bytes (formatting or key order)'}. "
        "REGEN_ADVISORY_GOLDEN=1 rewrites the goldens after a reviewed change.")


def _assert_queue_file_matches(actual: bytes, expected: bytes) -> None:
    """Byte-equal to the golden (see the comment above)."""
    _assert_bytes_match(actual, expected, "queue file")


def _assert_recommendations_match(actual: bytes, expected: bytes) -> None:
    """Byte-equal to the golden (see the comment above)."""
    _assert_bytes_match(actual, expected, "recommendations")


