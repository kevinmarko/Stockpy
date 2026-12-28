"""
tests/test_metrics_api.py
=========================
Fully-offline tests for the standalone ``api/metrics_api.py`` FastAPI service
(port 8604). Bars are synthesized (no live fetch); the fast engines
(ProcessingEngine, SignalAggregator) run for real to PROVE the fixed engine
calls (``{symbol: df}`` dict, ``res[symbol]`` read, ``SignalAggregator``-based
per-module breakdown), while the heavy/slow engines (ForecastingEngine,
``build_premium_directive``) are mocked for determinism.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from settings import settings
import api.metrics_api as metrics_api
from data.market_data import MarketDataError

# Starlette's TestClient defaults request.client.host to the literal
# string "testclient" -- NOT loopback -- which would trip
# api.auth.require_read_token's new fail-closed-when-non-loopback branch
# on every one of this file's existing zero-config-behavior assertions.
# An explicit loopback host here is what these tests have always meant.
client = TestClient(metrics_api.app, client=("127.0.0.1", 54123))


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


def _synthetic_bars(n: int = 260) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=n, freq="B")
    rng = np.random.default_rng(0)
    close = 100 + np.cumsum(rng.normal(0.1, 1.0, n))
    return pd.DataFrame(
        {
            "Open": close,
            "High": close + 1.0,
            "Low": close - 1.0,
            "Close": close,
            "Volume": [1_000_000.0] * n,
        },
        index=idx,
    )


class _FakeProvider:
    def __init__(self, fundamentals=None, quote=None):
        self._fundamentals = fundamentals if fundamentals is not None else {
            "trailingPE": 25.0,
            "sector": "Technology",
            "returnOnEquity": 0.30,
        }
        self._quote = quote

    def get_fundamentals(self, symbol):
        return self._fundamentals

    def get_latest_quote(self, symbol):
        if self._quote is None:
            raise MarketDataError("no quote")
        return self._quote


def _quote(price=105.0):
    return SimpleNamespace(
        symbol="AAPL",
        price=price,
        bid=price - 0.1,
        ask=price + 0.1,
        timestamp=datetime.now(timezone.utc),
        is_stale=True,
        source="test",
    )


@pytest.fixture
def bars_and_provider(monkeypatch):
    """Point _fetch_bars at synthetic bars and get_provider at a fake provider."""
    bars = _synthetic_bars()
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: bars)
    provider = _FakeProvider(quote=_quote())
    monkeypatch.setattr(metrics_api, "get_provider", lambda: provider)
    return bars, provider


# ---------------------------------------------------------------------------
# /health + auth
# ---------------------------------------------------------------------------


def test_health_open_no_auth():
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "service": "metrics_api"}


def test_401_with_wrong_token():
    with mock.patch.object(settings, "STATE_API_TOKEN", "secret"):
        resp = client.get("/metrics/technicals/AAPL", headers={"Authorization": "Bearer nope"})
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# GET /metrics/technicals/{symbol}  (real ProcessingEngine)
# ---------------------------------------------------------------------------


def test_technicals_real_last_row_dict(bars_and_provider):
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/technicals/AAPL")
    assert resp.status_code == 200
    body = resp.json()
    # Real ProcessingEngine last-row indicator dict — proves {symbol: df} + res[symbol].
    assert isinstance(body, dict)
    assert "RSI" in body and "ATR" in body and "MACD_Line" in body


def test_technicals_404_no_bars(monkeypatch):
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: None)
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/technicals/ZZZZ")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# GET /metrics/forecast/{symbol}  (ForecastingEngine mocked for speed)
# ---------------------------------------------------------------------------


def test_forecast_shape_and_call_signature(monkeypatch):
    bars = _synthetic_bars()
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: bars)
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider(quote=_quote()))

    captured = {}

    class _FakeFE:
        def generate_forecast(self, row, current_price, history_series=None, history_df=None, **kw):
            captured["row"] = row
            captured["current_price"] = current_price
            captured["history_df"] = history_df
            return {"Forecast_30": 110.0, "MC_Upper": float("nan")}

    monkeypatch.setattr(metrics_api, "ForecastingEngine", _FakeFE)
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/forecast/AAPL")
    assert resp.status_code == 200
    body = resp.json()
    assert body["Forecast_30"] == 110.0
    assert body["MC_Upper"] is None  # NaN → null
    # Proves the FIX: row is a pd.Series (not tech_df.iloc[-1]) + real history_df passed.
    assert isinstance(captured["row"], pd.Series)
    assert captured["history_df"] is bars
    assert captured["current_price"] == 105.0


def test_forecast_endpoint_never_persists(monkeypatch):
    """A read endpoint writes no ledger rows or model-cache artifact (batch review 31)."""
    bars = _synthetic_bars()
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: bars)
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider(quote=_quote()))
    seen = {}

    class _FakeFE:
        def generate_forecast(self, row, current_price, **kw):
            seen.update(kw)
            return {"Forecast_30": 110.0}

    monkeypatch.setattr(metrics_api, "ForecastingEngine", _FakeFE)
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/forecast/AAPL")
    assert resp.status_code == 200
    assert seen.get("persist") is False


def test_forecast_404_no_bars(monkeypatch):
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: None)
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/forecast/ZZZZ")
    assert resp.status_code == 404


def test_forecast_has_no_attention_key(monkeypatch):
    """The BERT-LLA attention overlay was archived (forecasting rebuild F4
    part 1): the response is exactly the engine's result dict, with no
    leftover ``attention`` key."""
    bars = _synthetic_bars()
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: bars)
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider(quote=_quote()))

    class _FakeFE:
        def generate_forecast(self, row, current_price, history_series=None, history_df=None, **kw):
            return {"Forecast_30": 110.0}

    monkeypatch.setattr(metrics_api, "ForecastingEngine", _FakeFE)
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/forecast/AAPL")
    assert resp.status_code == 200
    assert resp.json() == {"Forecast_30": 110.0}


# (GET /metrics/options/{symbol} and GET /metrics/options/analytics/{symbol}
# were removed with the options desk, 2026-09, step 3e -- their tests were
# removed from this file in the same pass.)


# ---------------------------------------------------------------------------
# GET /metrics/models/comparison  (honesty: no fabricated performance curve)
# ---------------------------------------------------------------------------


def test_model_comparison_reports_unavailable_not_fabricated():
    """SF-GARCH-LSTM/Bond-BERT are undeployed ridge-regression stand-ins
    (legacy/ml/models/sf_garch_lstm.py, ml/models/bond_bert.py) with no registry
    entry or production caller -- there is no real backtested return history
    to compare, so the endpoint must report empty/synthetic rather than the
    previous hardcoded fixed curve."""
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/models/comparison")
    assert resp.status_code == 200
    body = resp.json()
    assert body["data"] == []
    assert body["is_synthetic"] is True


# ---------------------------------------------------------------------------
# GET /metrics/signals/registry  (real registry)
# ---------------------------------------------------------------------------


def test_signal_registry_real_fields():
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/signals/registry")
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == len(body["registry"])
    assert body["count"] > 0
    entry = body["registry"][0]
    # Only real fields — SignalModule has no signal_type/description.
    assert set(entry.keys()) == {"id", "weight", "disabled"}
    assert isinstance(entry["id"], str)


# ---------------------------------------------------------------------------
# GET /metrics/signals/{symbol}  (advisory mocked, real aggregator)
# ---------------------------------------------------------------------------


def test_symbol_signals_breakdown_shape(monkeypatch):
    bars = _synthetic_bars()
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: bars)
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider(quote=_quote()))
    # advisory.evaluate is authoritative for action + conviction — stub it.
    monkeypatch.setattr(
        metrics_api.engine.advisory, "evaluate",
        lambda **kw: SimpleNamespace(action="BUY", conviction=0.7),
    )
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/signals/AAPL")
    assert resp.status_code == 200
    body = resp.json()
    assert body["symbol"] == "AAPL"
    assert body["action"] == "BUY"
    assert body["conviction"] == 0.7
    assert isinstance(body["final_score"], int)
    assert isinstance(body["modules"], list) and len(body["modules"]) > 0
    m0 = body["modules"][0]
    # Frozen module shape — proves Recommendation.score/.signals were NOT used.
    assert set(m0.keys()) == {"name", "score", "weight", "contribution"}


_CYCLE_CONTEXT_MODULES = {
    "cross_sectional_momentum",
    "multifactor",
    "news_catalyst",
    "sector_quality_rank",
}


def test_breakdown_row_carries_symbol_for_cross_sectional_modules(monkeypatch):
    """The breakdown row must carry ``Symbol`` -- the cross-sectional modules
    key their lookups on row["Symbol"] (the row previously had only
    ``ticker``, so they could never find the symbol)."""
    bars = _synthetic_bars()
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: bars)
    seen_rows = []
    real_aggregate = metrics_api.SignalAggregator.aggregate

    def _spy(self, row, context):
        seen_rows.append(row)
        return real_aggregate(self, row, context)

    monkeypatch.setattr(metrics_api.SignalAggregator, "aggregate", _spy)
    metrics_api._module_breakdown("AAPL", _FakeProvider(quote=_quote()))
    assert seen_rows and seen_rows[0]["Symbol"] == "AAPL"
    assert seen_rows[0]["ticker"] == "AAPL"


def test_needs_cycle_context_modules_are_null_not_zero(monkeypatch):
    """Modules whose compute reads once-per-cycle pre_compute state cannot be
    scored in this single-symbol view: score/contribution are None
    ("unavailable: needs cycle context"), never a fabricated 0.0."""
    bars = _synthetic_bars()
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: bars)
    out = metrics_api._module_breakdown("AAPL", _FakeProvider(quote=_quote()))
    by_name = {m["name"]: m for m in out["modules"]}
    present = _CYCLE_CONTEXT_MODULES & set(by_name)
    assert present, f"expected cross-sectional modules in {sorted(by_name)}"
    for name in present:
        assert by_name[name]["score"] is None, name
        assert by_name[name]["contribution"] is None, name
        # weight stays the real configured weight (display context).
        assert by_name[name]["weight"] == float(settings.SIGNAL_WEIGHTS.get(name, 0.0))
    # Per-ticker modules (no pre_compute override) still report real scores.
    per_ticker = [
        m for n, m in by_name.items()
        if not metrics_api._needs_cycle_context(metrics_api.global_registry.get_all()[n])
    ]
    assert any(m["score"] is not None for m in per_ticker)


def test_needs_cycle_context_detects_pre_compute_override():
    from signals.base import SignalModule

    registered = metrics_api.global_registry.get_all()
    flagged = {n for n, m in registered.items() if metrics_api._needs_cycle_context(m)}
    assert _CYCLE_CONTEXT_MODULES <= flagged
    for n in flagged:
        assert type(registered[n]).pre_compute is not SignalModule.pre_compute
    for n in set(registered) - flagged:
        assert type(registered[n]).pre_compute is SignalModule.pre_compute


def test_signal_importance_cycle_context_modules_are_honest_empty_rows(monkeypatch):
    """Through the importance aggregation, a cycle-context module scores 0
    symbols -> mean_abs_contribution null (never counted as a 0)."""
    bars = _synthetic_bars()
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: bars)
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider(quote=_quote()))
    out = metrics_api._signal_importance(["AAPL", "MSFT"])
    rows = {r["name"]: r for r in out["rows"]}
    for name in _CYCLE_CONTEXT_MODULES & set(rows):
        assert rows[name]["mean_abs_contribution"] is None
        assert rows[name]["n_symbols_scored"] == 0


def test_symbol_signals_no_bars_empty_modules(monkeypatch):
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: None)
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider())
    monkeypatch.setattr(
        metrics_api.engine.advisory, "evaluate",
        lambda **kw: SimpleNamespace(action="HOLD", conviction=0.55),
    )
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/signals/ZZZZ")
    assert resp.status_code == 200
    body = resp.json()
    assert body["action"] == "HOLD"
    assert body["final_score"] is None  # honest: not computable → null
    assert body["modules"] == []


def _newest_bar(**values) -> pd.DataFrame:
    """Synthetic bars whose newest row is overwritten: ``_newest_bar()`` blanks all of it."""
    bars = _synthetic_bars()
    for column in values or dict.fromkeys(bars.columns):
        bars.iloc[-1, bars.columns.get_loc(column)] = values.get(column, float("nan"))
    return bars


def _signals_response(monkeypatch, bars, quote):
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: bars)
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider(quote=quote))
    monkeypatch.setattr(
        metrics_api.engine.advisory, "evaluate",
        lambda **kw: SimpleNamespace(action="HOLD", conviction=0.55),
    )
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        # A handler exception must read as the 500 the browser sees.
        lenient = TestClient(
            metrics_api.app, client=("127.0.0.1", 54123), raise_server_exceptions=False
        )
        return lenient.get("/metrics/signals/AAPL")


def test_symbol_signals_blank_newest_bar_is_no_data_not_a_500(monkeypatch):
    """A blank newest bar is kept in the store on purpose
    (docs/known_issues/missing_close_bars_2026_12.md); ``int(NaN)`` on its volume was a 500 even
    with a good live quote."""
    resp = _signals_response(monkeypatch, _newest_bar(), _quote())
    assert resp.status_code == 200
    body = resp.json()
    assert (body["action"], body["final_score"], body["modules"]) == ("HOLD", None, [])


@pytest.mark.parametrize("columns", [("Open", "High", "Low", "Close"), ("High", "Low"), ("Open",)])
def test_symbol_signals_bar_with_volume_but_blank_prices_is_not_scored(monkeypatch, columns):
    """The usual blank bar still has a volume. MarketBarDTO's High/Low clamp then turned a good
    quote into a NaN close, and the modules scored it."""
    resp = _signals_response(monkeypatch, _newest_bar(**dict.fromkeys(columns, float("nan"))), _quote())
    assert resp.status_code == 200
    assert (resp.json()["final_score"], resp.json()["modules"]) == (None, [])


def test_symbol_signals_blank_close_alone_is_priced_by_the_quote(monkeypatch):
    resp = _signals_response(monkeypatch, _newest_bar(Close=float("nan")), _quote())
    assert resp.status_code == 200
    assert resp.json()["final_score"] is not None and resp.json()["modules"]


def test_symbol_signals_infinite_volume_is_no_data_not_a_500(monkeypatch):
    resp = _signals_response(monkeypatch, _newest_bar(Volume=float("inf")), _quote())
    assert resp.status_code == 200
    assert (resp.json()["final_score"], resp.json()["modules"]) == (None, [])


@pytest.mark.parametrize("quote", [None, float("nan"), 0.0, -5.0, float("inf")])
def test_symbol_signals_without_any_usable_price_is_no_data(monkeypatch, quote):
    resp = _signals_response(
        monkeypatch, _newest_bar(Close=float("nan")), None if quote is None else _quote(quote)
    )
    assert resp.status_code == 200
    body = resp.json()
    assert (body["final_score"], body["modules"]) == (None, [])


@pytest.mark.parametrize("quote", [float("nan"), 0.0, -5.0, float("inf")])
def test_current_price_unusable_quote_falls_back_to_the_bar_close(monkeypatch, quote):
    bars = _synthetic_bars()
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider(quote=_quote(quote)))
    assert metrics_api._current_price("AAPL", bars) == pytest.approx(bars["Close"].iloc[-1])


@pytest.mark.parametrize("stored_close,expected", [(98.0, 98.0), (float("nan"), None)])
def test_current_price_does_not_use_yahoos_previous_close(monkeypatch, stored_close, expected):
    """Same rule as the advisory, whose action is shown beside these scores."""
    quote = _quote(105.0)
    quote.from_previous_close = True
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider(quote=quote))
    price = metrics_api._current_price("AAPL", _newest_bar(Close=stored_close))
    assert (None if np.isnan(price) else price) == expected


def test_current_price_keeps_a_usable_quote(monkeypatch):
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider(quote=_quote(105.0)))
    assert metrics_api._current_price("AAPL", _synthetic_bars()) == 105.0


def test_signal_importance_leaves_an_unpriced_symbol_out_of_the_averages(monkeypatch):
    frames = {"GOOD": _synthetic_bars(), "NOPX": _newest_bar(Close=float("nan"))}
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: frames.get(sym, frames["GOOD"]))
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider(quote=None))
    both = metrics_api._signal_importance(["GOOD", "NOPX"])
    assert (both["n_symbols_requested"], both["n_symbols_scored"]) == (2, 1)
    assert both["rows"] == metrics_api._signal_importance(["GOOD"])["rows"]


def test_forecast_without_a_price_still_returns_blanks(monkeypatch):
    """The forecast screen's no-price state is unchanged: a 200 whose numbers are null."""
    bars = _newest_bar(Close=float("nan"))
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: bars)
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider(quote=None))
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/forecast/AAPL")
    assert resp.status_code == 200
    body = resp.json()
    assert [body[k] for k in ("Forecast_10", "Forecast_30", "Forecast_60", "Forecast_90")] == [None] * 4


# ---------------------------------------------------------------------------
# GET /metrics/signals/importance  (universe-wide driver weights — NOT SHAP)
# ---------------------------------------------------------------------------


def test_signal_importance_shape_and_sort_order(monkeypatch):
    """Real SignalAggregator run (via _module_breakdown, same fakes as the
    per-symbol endpoint) across 2 symbols — proves the aggregation wraps the
    real per-symbol machinery rather than a hand-rolled duplicate."""
    bars = _synthetic_bars()
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: bars)
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider(quote=_quote()))

    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/signals/importance?symbols=AAPL,MSFT")
    assert resp.status_code == 200
    body = resp.json()
    assert body["n_symbols_requested"] == 2
    assert isinstance(body["rows"], list) and len(body["rows"]) > 0
    row0 = body["rows"][0]
    assert set(row0.keys()) == {"name", "mean_abs_contribution", "n_symbols_scored"}
    scored = [r for r in body["rows"] if r["mean_abs_contribution"] is not None]
    assert scored == sorted(scored, key=lambda r: -r["mean_abs_contribution"])


def test_signal_importance_docstring_disclaims_shap_never_claims_it():
    """Machine-checkable guard for the honesty rule in AGENTS.md §2: the
    function's own docstring must disclaim SHAP/feature-importance rather
    than silently drifting toward claiming it — catches a future edit that
    relabels this metric without re-reading why it was deliberately not
    called SHAP in the first place."""
    import inspect

    doc = inspect.getdoc(metrics_api._signal_importance) or ""
    assert "NOT SHAP" in doc or "not SHAP" in doc.lower()
    assert "Shapley" in doc


def test_signal_importance_excludes_none_scores_from_mean_not_counted_as_zero(monkeypatch):
    """A module that scored on only 1 of 2 requested symbols must average
    over that 1 real score, never treat the missing symbol as a 0
    contribution (which would silently pull the mean toward zero)."""
    def _fake_breakdown(symbol, provider, benchmark_cache=None):
        if symbol == "AAPL":
            return {
                "final_score": 10,
                "modules": [{"name": "mod_a", "score": 0.5, "weight": 10.0, "contribution": 5.0}],
            }
        # MSFT: mod_a did not run this cycle.
        return {
            "final_score": 10,
            "modules": [{"name": "mod_a", "score": None, "weight": 10.0, "contribution": None}],
        }

    monkeypatch.setattr(metrics_api, "_module_breakdown", _fake_breakdown)
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider())

    result = metrics_api._signal_importance(["AAPL", "MSFT"])
    row = next(r for r in result["rows"] if r["name"] == "mod_a")
    assert row["n_symbols_scored"] == 1
    assert row["mean_abs_contribution"] == pytest.approx(5.0)  # NOT (5.0 + 0.0) / 2 = 2.5


def test_signal_importance_module_with_zero_scored_symbols_is_null_not_zero(monkeypatch):
    """A registered module that scores NOTHING in this batch still appears
    in rows (union with the real registry), with mean_abs_contribution: None
    and n_symbols_scored: 0 — never a fabricated 0.0 (CONSTRAINT #4)."""
    monkeypatch.setattr(
        metrics_api, "_module_breakdown", lambda symbol, provider, benchmark_cache=None: {"final_score": 10, "modules": []}
    )
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider())

    result = metrics_api._signal_importance(["AAPL"])
    assert len(result["rows"]) > 0  # union with the real registry, not empty
    for row in result["rows"]:
        assert row["mean_abs_contribution"] is None
        assert row["n_symbols_scored"] == 0
    assert result["n_symbols_scored"] == 0


def test_signal_importance_caps_symbol_count(monkeypatch):
    seen_symbols = []

    def _fake_breakdown(symbol, provider, benchmark_cache=None):
        seen_symbols.append(symbol)
        return {"final_score": 10, "modules": []}

    monkeypatch.setattr(metrics_api, "_module_breakdown", _fake_breakdown)
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider())

    many = [f"SYM{i}" for i in range(metrics_api._MAX_IMPORTANCE_SYMBOLS + 10)]
    result = metrics_api._signal_importance(many)
    assert result["n_symbols_requested"] == metrics_api._MAX_IMPORTANCE_SYMBOLS
    assert len(seen_symbols) == metrics_api._MAX_IMPORTANCE_SYMBOLS


def test_signal_importance_dedupes_case_insensitively(monkeypatch):
    seen_symbols = []

    def _fake_breakdown(symbol, provider, benchmark_cache=None):
        seen_symbols.append(symbol)
        return {"final_score": 10, "modules": []}

    monkeypatch.setattr(metrics_api, "_module_breakdown", _fake_breakdown)
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider())

    result = metrics_api._signal_importance(["aapl", "AAPL", " Aapl "])
    assert result["n_symbols_requested"] == 1
    assert seen_symbols == ["AAPL"]


def test_signal_importance_one_symbol_failure_does_not_abort_batch(monkeypatch):
    """A single symbol's compute failure (CONSTRAINT #6) is logged and
    skipped — the batch still aggregates the symbols that succeeded."""
    def _fake_breakdown(symbol, provider, benchmark_cache=None):
        if symbol == "BAD":
            raise RuntimeError("simulated failure")
        return {
            "final_score": 10,
            "modules": [{"name": "mod_a", "score": 0.5, "weight": 10.0, "contribution": 5.0}],
        }

    monkeypatch.setattr(metrics_api, "_module_breakdown", _fake_breakdown)
    monkeypatch.setattr(metrics_api, "get_provider", lambda: _FakeProvider())

    result = metrics_api._signal_importance(["BAD", "AAPL"])
    row = next(r for r in result["rows"] if r["name"] == "mod_a")
    assert row["n_symbols_scored"] == 1
    assert row["mean_abs_contribution"] == pytest.approx(5.0)


def test_signal_importance_endpoint_requires_symbols_param():
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/signals/importance")
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# GET /metrics/sentiment/{symbol}  (SentimentRiskEngine mocked for determinism)
# ---------------------------------------------------------------------------


class _FakeSentimentEngine:
    """Stand-in for SentimentRiskEngine — returns a canned SentimentResult."""

    def __init__(self, result):
        self._result = result

    async def get_live_sentiment(self, ticker, date, returns):
        return self._result


def test_sentiment_unavailable_returns_honest_200_not_exception(monkeypatch):
    """Agent unavailable is a legitimate, expected state (matching the
    api/pilots_api.py cold-start-degrades-to-honest-empty-shape convention):
    an honest 200 with null sentiment fields + source, NEVER an HTTPException."""
    from sentiment_risk_engine import SentimentResult

    bars = _synthetic_bars()
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: bars)

    canned = SentimentResult(
        ticker="AAPL",
        date=datetime(2026, 7, 20, tzinfo=timezone.utc),
        sentiment_score=None,
        sentiment_intensity=None,
        credibility_score=None,
        # Independent GARCH computation — can be real even when the agent
        # itself is unavailable.
        volatility_persistence=0.93,
        source="unavailable",
    )
    monkeypatch.setattr(metrics_api, "SentimentRiskEngine", lambda: _FakeSentimentEngine(canned))

    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/sentiment/AAPL")
    assert resp.status_code == 200
    body = resp.json()
    assert body["source"] == "unavailable"
    assert body["sentiment_score"] is None
    assert body["sentiment_intensity"] is None
    assert body["credibility_score"] is None
    assert body["volatility_persistence"] == 0.93


def test_sentiment_agent_success_returns_populated_shape(monkeypatch):
    from sentiment_risk_engine import SentimentResult

    bars = _synthetic_bars()
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: bars)

    canned = SentimentResult(
        ticker="AAPL",
        date=datetime(2026, 7, 20, tzinfo=timezone.utc),
        sentiment_score=0.4,
        sentiment_intensity=0.7,
        credibility_score=0.85,
        volatility_persistence=0.9,
        source="antigravity_agent",
    )
    monkeypatch.setattr(metrics_api, "SentimentRiskEngine", lambda: _FakeSentimentEngine(canned))

    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/sentiment/AAPL")
    assert resp.status_code == 200
    body = resp.json()
    assert body["source"] == "antigravity_agent"
    assert body["sentiment_score"] == 0.4
    assert body["sentiment_intensity"] == 0.7
    assert body["credibility_score"] == 0.85


def test_sentiment_404_no_bars(monkeypatch):
    """Genuinely missing bar data (can't compute returns at all) still 404s."""
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: None)
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/sentiment/ZZZZ")
    assert resp.status_code == 404


def _canned_catalyst_details() -> dict:
    return {
        "symbol": "AAPL",
        "headlines": [
            {
                "title": "Apple beats and raises guidance",
                "publisher": "example.com",
                "url": "https://example.com/aapl-1",
                "published_at": "2026-08-01T09:30:00+00:00",
                "score": 0.6,
                "probabilities": {"positive": 0.8, "neutral": 0.15, "negative": 0.05},
            },
        ],
        "earnings_catalyst": {
            "next_earnings_date": "2026-09-01",
            "hours_to_earnings": 500.0,
            "status": "normal",
            "multiplier": 1.0,
        },
        "provider_used": "fmp",
        "source_breakdown": {"example.com": 1},
        "raw_sentiment_avg": 0.6,
        "dampened_sentiment_score": 0.6,
    }


def test_sentiment_includes_news_catalyst_fields(monkeypatch):
    """GET /metrics/sentiment/{symbol} merges
    get_symbol_news_catalyst_details() (run concurrently via asyncio.gather)
    into the response -- headlines / earnings_catalyst / provider_used (and
    the supporting source_breakdown / raw_sentiment_avg /
    dampened_sentiment_score fields) all surface."""
    from sentiment_risk_engine import SentimentResult

    bars = _synthetic_bars()
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: bars)

    canned_sentiment = SentimentResult(
        ticker="AAPL",
        date=datetime(2026, 7, 20, tzinfo=timezone.utc),
        sentiment_score=0.4,
        sentiment_intensity=0.7,
        credibility_score=0.85,
        volatility_persistence=0.9,
        source="antigravity_agent",
    )
    monkeypatch.setattr(metrics_api, "SentimentRiskEngine", lambda: _FakeSentimentEngine(canned_sentiment))
    monkeypatch.setattr(
        metrics_api, "get_symbol_news_catalyst_details", lambda symbol: _canned_catalyst_details()
    )

    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/sentiment/AAPL")
    assert resp.status_code == 200
    body = resp.json()

    # Antigravity-agent fields untouched by the merge.
    assert body["sentiment_score"] == 0.4
    assert body["source"] == "antigravity_agent"

    # New news-catalyst fields.
    assert len(body["headlines"]) == 1
    assert body["headlines"][0]["publisher"] == "example.com"
    assert body["headlines"][0]["probabilities"]["positive"] == 0.8
    assert body["earnings_catalyst"]["status"] == "normal"
    assert body["earnings_catalyst"]["multiplier"] == 1.0
    assert body["provider_used"] == "fmp"
    assert body["source_breakdown"] == {"example.com": 1}
    assert body["raw_sentiment_avg"] == 0.6
    assert body["dampened_sentiment_score"] == 0.6


def test_sentiment_news_catalyst_failure_degrades_gracefully(monkeypatch):
    """A news-catalyst-helper failure must NOT break the whole response --
    it degrades to headlines: [], earnings_catalyst: None, provider_used:
    "none", while the Antigravity-agent sentiment fields are unaffected."""
    from sentiment_risk_engine import SentimentResult

    bars = _synthetic_bars()
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: bars)

    canned_sentiment = SentimentResult(
        ticker="AAPL",
        date=datetime(2026, 7, 20, tzinfo=timezone.utc),
        sentiment_score=0.4,
        sentiment_intensity=0.7,
        credibility_score=0.85,
        volatility_persistence=0.9,
        source="antigravity_agent",
    )
    monkeypatch.setattr(metrics_api, "SentimentRiskEngine", lambda: _FakeSentimentEngine(canned_sentiment))

    def _raise(symbol):
        raise RuntimeError("simulated news catalyst failure")

    monkeypatch.setattr(metrics_api, "get_symbol_news_catalyst_details", _raise)

    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/sentiment/AAPL")
    assert resp.status_code == 200
    body = resp.json()

    assert body["sentiment_score"] == 0.4
    assert body["source"] == "antigravity_agent"
    assert body["headlines"] == []
    assert body["earnings_catalyst"] is None
    assert body["provider_used"] == "none"


def test_sentiment_agent_failure_still_404s_even_with_catalyst_ok(monkeypatch):
    """A SentimentRiskEngine failure still 404s (existing contract)
    regardless of whether the concurrently-run news-catalyst call succeeds."""
    bars = _synthetic_bars()
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: bars)

    class _FailingEngine:
        async def get_live_sentiment(self, ticker, date, returns):
            raise RuntimeError("simulated engine failure")

    monkeypatch.setattr(metrics_api, "SentimentRiskEngine", lambda: _FailingEngine())
    monkeypatch.setattr(
        metrics_api, "get_symbol_news_catalyst_details", lambda symbol: _canned_catalyst_details()
    )

    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/sentiment/AAPL")
    assert resp.status_code == 404


def _canned_sentiment_for_snapshot_tests():
    from sentiment_risk_engine import SentimentResult

    return SentimentResult(
        ticker="AAPL",
        date=datetime(2026, 7, 20, tzinfo=timezone.utc),
        sentiment_score=0.4,
        sentiment_intensity=0.7,
        credibility_score=0.85,
        volatility_persistence=0.9,
        source="antigravity_agent",
    )


def _mock_sentiment_call_chain(monkeypatch):
    """Shared plumbing for the snapshot-lookup tests below: real bars, a
    canned SentimentResult, and a canned (empty) news-catalyst response --
    isolating the assertions to the new attention_score/sector_heat_factor
    lookup this diff adds."""
    bars = _synthetic_bars()
    monkeypatch.setattr(metrics_api, "_fetch_bars", lambda sym, lb: bars)
    monkeypatch.setattr(
        metrics_api, "SentimentRiskEngine", lambda: _FakeSentimentEngine(_canned_sentiment_for_snapshot_tests())
    )
    monkeypatch.setattr(
        metrics_api, "get_symbol_news_catalyst_details", lambda symbol: _canned_catalyst_details()
    )


def test_sentiment_attention_and_sector_heat_populated_from_snapshot(monkeypatch):
    """attention_score/sector_heat_factor are pulled from the matching
    state_snapshot.json signals[] entry for this symbol."""
    _mock_sentiment_call_chain(monkeypatch)
    monkeypatch.setattr(
        metrics_api,
        "load_snapshot",
        lambda: {"signals": [{"symbol": "AAPL", "attention_score": 1.23, "sector_heat_factor": 4.56}]},
    )

    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/sentiment/AAPL")
    assert resp.status_code == 200
    body = resp.json()
    assert body["attention_score"] == 1.23
    assert body["sector_heat_factor"] == 4.56


def test_sentiment_attention_and_sector_heat_null_on_symbol_miss(monkeypatch):
    """A snapshot with no matching signals[] entry for this symbol degrades
    to null (never a fabricated 0.0), not an error -- CONSTRAINT #4."""
    _mock_sentiment_call_chain(monkeypatch)
    monkeypatch.setattr(
        metrics_api,
        "load_snapshot",
        lambda: {"signals": [{"symbol": "MSFT", "attention_score": 1.23, "sector_heat_factor": 4.56}]},
    )

    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/sentiment/AAPL")
    assert resp.status_code == 200
    body = resp.json()
    assert body["attention_score"] is None
    assert body["sector_heat_factor"] is None


def test_sentiment_attention_and_sector_heat_case_insensitive_match(monkeypatch):
    """A signals[] entry whose symbol isn't already uppercase (neither
    snapshot writer normalizes it -- see pilots/symbols.py::find_signal)
    still matches an upper-cased request symbol."""
    _mock_sentiment_call_chain(monkeypatch)
    monkeypatch.setattr(
        metrics_api,
        "load_snapshot",
        lambda: {"signals": [{"symbol": "aapl", "attention_score": 1.23, "sector_heat_factor": 4.56}]},
    )

    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/sentiment/AAPL")
    assert resp.status_code == 200
    body = resp.json()
    assert body["attention_score"] == 1.23
    assert body["sector_heat_factor"] == 4.56


def test_sentiment_malformed_snapshot_degrades_instead_of_500(monkeypatch):
    """A malformed snapshot (signals not a list) must not crash the request
    -- it degrades to null attention_score/sector_heat_factor, dead-letter
    safe per CONSTRAINT #6, same as every other pilots/symbols.py-based
    snapshot reader in this codebase."""
    _mock_sentiment_call_chain(monkeypatch)
    monkeypatch.setattr(metrics_api, "load_snapshot", lambda: {"signals": "not-a-list"})

    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        resp = client.get("/metrics/sentiment/AAPL")
    assert resp.status_code == 200
    body = resp.json()
    assert body["attention_score"] is None
    assert body["sector_heat_factor"] is None


# TestCORSLanTailscale (the LAN/Tailscale-origin reflection contract) lives
# in tests/test_cors_lan_tailscale_contract.py, shared byte-for-byte with
# control_api/data_api/pilots_api/state_api's identical versions of this test.
