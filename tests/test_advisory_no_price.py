"""``engine.advisory.evaluate()`` never acts on a symbol it has no price for.

Before 2026-12-28 a NaN (or +inf) price passed the ``<= 0`` guard: a failed quote plus a NaN last
close re-assigned the close ``_latest_bar_close`` had just rejected, and a quote that returned NaN
was taken as it came. Both produced sized BUY / SELL recommendations labelled
``price_source="live_quote"``, which is what the Robinhood queue requires for ``allow_place``
(docs/known_issues/advisory_no_price_sized_buy_2026_12.md). Fully offline.
"""

from __future__ import annotations

import unittest.mock as mock
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from data.market_data import Quote, YFinanceProvider
from execution import queue_builder as qb
from tests.test_advisory import (
    _MOCK_TECH,
    _PassthroughHistoricalStore,
    _StubPortfolioPosition,
    _make_account_snapshot,
    _make_bars,
    _make_market_provider,
)
from tests.test_queue_builder import _RTH, _Pos, _calm_macro, _rr

_NAN, _INF = float("nan"), float("inf")


@pytest.fixture(autouse=True)
def _passthrough_historical_store():
    with patch("engine.advisory.HistoricalStore", side_effect=_PassthroughHistoricalStore):
        with patch("engine.advisory._HISTORICAL_STORE", None):
            yield


@pytest.fixture
def live_cap(monkeypatch):
    monkeypatch.setattr(qb, "_max_notional", lambda: 5000.0)


def _market(*, quote=None, last_close=None):
    """``quote=None``: the quote call raises; else it returns that price. ``last_close``
    overwrites the newest bar's close."""
    bars = _make_bars(252, 100.0)
    if last_close is not None:
        bars.iloc[-1, bars.columns.get_loc("Close")] = last_close
    market = _make_market_provider(bars=bars, quote_raise=quote is None)
    if quote is not None:
        market.get_latest_quote.return_value = Quote(
            symbol="TEST", price=quote, bid=_NAN, ask=_NAN, timestamp=None, is_stale=False, source="stub",
        )
    return market


def _evaluate(market, *, signal="STRONG BUY", position=None, forecast=110.0, **kw):
    """Real evaluate() with every input that would let it size a BUY or issue a SELL."""
    from engine.advisory import evaluate
    from transactions_store import TransactionsStore

    with mock.patch("engine.advisory.ProcessingEngine") as MockPE, \
         mock.patch("engine.advisory.ForecastingEngine") as MockFE, \
         mock.patch("engine.advisory.GarchVolatilityEstimator") as MockG, \
         mock.patch("engine.advisory.StrategyEngine") as MockSE, \
         mock.patch("engine.advisory.aggregate_kelly_lower_bound",
                    return_value=(0.04, 40, 40, "kelly_lower_bound")):
        MockPE.return_value.calculate_technical_metrics.return_value = {"TEST": _MOCK_TECH}
        MockFE.return_value.generate_forecast.return_value = {"Forecast_30": forecast}
        MockG.return_value.estimate_gjr_garch_volatility_term_structure.return_value = {
            h: 0.18 for h in (1, 10, 30, 60, 90)
        }
        MockSE.return_value.evaluate_security.return_value = {
            "Action Signal": signal, "Score": 80, "Kelly Target": 0.02,
            "Regime_Multiplier": 1.0, "Meta_Label_Composite": 1.0,
        }
        return evaluate(
            "TEST", position=position, market=market, snapshot=_make_account_snapshot(),
            macro_dto=_calm_macro(), transactions_store=TransactionsStore(db_url="sqlite:///:memory:"),
            persist_forecast=False, **kw,
        )


def _assert_no_price_hold(rec):
    assert rec.action == "HOLD"
    assert rec.suggested_position_pct == 0.0
    assert rec.conviction == 0.0
    assert rec.price_source == "unavailable"


@pytest.mark.parametrize("close", [_NAN, _INF, -_INF, 0.0, -1.0])
def test_failed_quote_and_unusable_last_close_is_an_unsized_hold(close):
    _assert_no_price_hold(_evaluate(_market(last_close=close)))


@pytest.mark.parametrize("quote", [_NAN, _INF, -_INF, 0.0, -1.0])
def test_unusable_quote_and_unusable_last_close_is_an_unsized_hold(quote):
    _assert_no_price_hold(_evaluate(_market(quote=quote, last_close=_NAN)))


@pytest.mark.parametrize("quote", [None, _NAN])
def test_outside_live_quote_set_with_no_price_is_an_unsized_hold(quote):
    _assert_no_price_hold(_evaluate(_market(quote=quote, last_close=_NAN), live_quote=False))


@pytest.mark.parametrize("quote", [_NAN, _INF, -_INF, 0.0, -1.0])
def test_unusable_quote_is_never_labelled_live_quote(quote):
    """A good stored close still prices the name, honestly labelled and marked PARTIAL."""
    market = _market(quote=quote)
    rec = _evaluate(market)
    assert rec.price_source == "bar_close"
    assert rec.data_quality == "PARTIAL"
    assert rec.price_as_of == str(market.get_intraday_bars.return_value.index[-1].date())


@pytest.mark.parametrize("close", [_NAN, _INF])
def test_final_guard_rejects_a_non_finite_price_from_any_source(close):
    with patch("engine.advisory._latest_bar_close", return_value=(close, "2026-01-02")):
        _assert_no_price_hold(_evaluate(_market()))


def _yahoo_market(*, last_price, previous_close=90.0, last_close=None):
    """The market when FMP is down: the quote comes from the real Yahoo provider."""
    ticker = mock.MagicMock()
    ticker.fast_info = SimpleNamespace(
        last_price=last_price, previous_close=previous_close, bid=None, ask=None,
    )
    with patch("yfinance.Ticker", return_value=ticker):
        quote = YFinanceProvider().get_latest_quote("TEST")
    market = _market(quote=100.0, last_close=last_close)
    market.get_latest_quote.return_value = quote
    return market


@pytest.mark.parametrize("live_quote", [True, False])
@pytest.mark.parametrize("last_price", [None, _NAN])
def test_yahoo_previous_close_is_not_a_live_quote(last_price, live_quote):
    """The newest stored close prices the name: it can be a session newer than the previous close."""
    market = _yahoo_market(last_price=last_price)
    rec = _evaluate(market, live_quote=live_quote)
    assert rec.price_source == "bar_close"
    assert rec.price_as_of == str(market.get_intraday_bars.return_value.index[-1].date())
    if live_quote:
        assert rec.data_quality == "PARTIAL"


@pytest.mark.parametrize("live_quote", [True, False])
def test_yahoo_previous_close_and_no_stored_close_is_an_unsized_hold(live_quote):
    market = _yahoo_market(last_price=None, last_close=_NAN)
    _assert_no_price_hold(_evaluate(market, live_quote=live_quote))


def test_control_yahoo_last_price_is_still_a_stale_live_quote():
    rec = _evaluate(_yahoo_market(last_price=100.0))
    assert (rec.price_source, rec.data_quality) == ("live_quote", "STALE")


def test_a_recommendation_built_without_a_price_source_is_not_live():
    from engine.advisory import Recommendation

    rec = Recommendation(
        symbol="TEST", action="SELL", strategy="t", conviction=0.95, rationale="r",
        suggested_position_pct=0.0, forecast=None, key_indicators={}, data_quality="OK",
    )
    assert rec.price_source == "unavailable"


class TestQueueRefuses:
    """End to end, live mode with a notional cap: the configuration that places."""

    _HELD = {"TEST": _Pos("TEST", 10, 100.0, 120.0, 1200.0, 200.0)}

    def _intents(self, rec, *, held):
        return qb.build_execution_queue(
            _rr([rec], held=self._HELD if held else {}), mode="live", now=_RTH, macro_dto=_calm_macro(),
        )["intents"]

    def _rec(self, market, *, held):
        return _evaluate(
            market,
            signal="RISK REDUCE" if held else "STRONG BUY",
            position=_StubPortfolioPosition(
                symbol="TEST", quantity=10.0, average_cost=100.0, current_price=100.0,
                market_value=1_000.0, unrealized_pl=0.0, unrealized_pl_pct=0.0,
                dividends_received=0.0, name="Test Corp",
            ) if held else None,
        )

    @pytest.mark.parametrize("held", [False, True], ids=["buy", "held-sell"])
    def test_control_a_priced_recommendation_is_placeable(self, live_cap, held):
        """Proves the two refusals below are not vacuous."""
        (intent,) = self._intents(self._rec(_market(quote=100.0), held=held), held=held)
        assert intent["allow_place"] is True

    @pytest.mark.parametrize("held", [False, True], ids=["buy", "held-sell"])
    @pytest.mark.parametrize("quote", [None, _NAN], ids=["quote-raises", "quote-nan"])
    def test_no_price_queues_nothing(self, live_cap, monkeypatch, held, quote):
        import engine.advisory

        # A raising quote marks the result PARTIAL, whose conviction discount would keep it under
        # the queue floor whatever its price was. Switch that off so only the price can refuse.
        monkeypatch.setitem(engine.advisory.CONFIG, "conviction_partial_multiplier", 1.0)
        rec = self._rec(_market(quote=quote, last_close=_NAN), held=held)
        assert self._intents(rec, held=held) == []

    @pytest.mark.parametrize("held", [False, True], ids=["buy", "held-sell"])
    def test_nan_quote_with_a_good_close_is_never_placeable(self, live_cap, held):
        rec = self._rec(_market(quote=_NAN), held=held)
        assert all(not i["allow_place"] for i in self._intents(rec, held=held))

    @pytest.mark.parametrize("held", [False, True], ids=["buy", "held-sell"])
    @pytest.mark.parametrize("last_price,placeable", [(None, False), (100.0, True)],
                             ids=["previous-close", "control-last-price"])
    def test_yahoo_previous_close_is_refused_by_its_label(
        self, live_cap, monkeypatch, held, last_price, placeable
    ):
        """Both conviction discounts are off, so only the price label can refuse."""
        import engine.advisory

        monkeypatch.setitem(engine.advisory.CONFIG, "conviction_partial_multiplier", 1.0)
        monkeypatch.setitem(engine.advisory.CONFIG, "conviction_stale_multiplier", 1.0)
        rec = self._rec(_yahoo_market(last_price=last_price), held=held)
        (intent,) = self._intents(rec, held=held)
        assert intent["allow_place"] is placeable
        assert any("decision_price_not_live" in r for r in intent["gate_reasons"]) is not placeable

    @pytest.mark.parametrize("last_price,queued", [(None, []), (100.0, [True])],
                             ids=["previous-close", "control-last-price"])
    def test_loss_exit_on_a_yahoo_previous_close_is_not_placeable(self, live_cap, last_price, queued):
        """The case that was placeable with nothing switched off: a held loser with a bearish
        forecast turns a STRONG BUY into a SELL that keeps its 0.85 conviction, and 0.85 x 0.8
        (stale) = 0.68 clears the 0.65 SELL floor."""
        position = _StubPortfolioPosition(
            symbol="TEST", quantity=10.0, average_cost=130.0, current_price=100.0,
            market_value=1_000.0, unrealized_pl=-300.0, unrealized_pl_pct=-23.0,
            dividends_received=0.0, name="Test Corp",
        )
        rec = _evaluate(_yahoo_market(last_price=last_price), position=position, forecast=60.0)
        assert rec.action == "SELL"
        assert [i["allow_place"] for i in self._intents(rec, held=True)] == queued
