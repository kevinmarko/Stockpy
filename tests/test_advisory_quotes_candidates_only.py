"""Advisory live quotes only for symbols we might trade (ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY).

Covers the live-quote set (composition, fail-open, last-cycle persistence and the synthetic gate),
``engine.advisory.evaluate(live_quote=False)`` (zero quote calls, honest ``price_source``, score
invariance), ``AdvisoryOverlayStep`` wiring, and the queue (price_source is carried as information
and no order-placing field depends on the advisory price). Fully offline.
"""

from __future__ import annotations

import dataclasses
import json
import time
import unittest.mock as mock
from datetime import datetime, timezone
from typing import Any, Dict, List
from unittest.mock import patch

import pandas as pd
import pytest

from execution import queue_builder as qb
from pipeline import advisory_quote_set as aq
from tests.test_advisory import (
    _MOCK_TECH,
    _PassthroughHistoricalStore,
    _StubPortfolioPosition,
    _make_account_snapshot,
    _make_bars,
    _make_market_provider,
)
from tests.test_queue_builder import _RTH, _advisory_rec, _calm_macro, _rr


@pytest.fixture(autouse=True)
def _passthrough_historical_store():
    with patch("engine.advisory.HistoricalStore", side_effect=_PassthroughHistoricalStore):
        with patch("engine.advisory._HISTORICAL_STORE", None):
            yield


# ---------------------------------------------------------------------------
# evaluate(live_quote=...)
# ---------------------------------------------------------------------------

def _evaluate(market, symbol="TEST", *, position=None, signal="BUY", **kw):
    from engine.advisory import evaluate
    from transactions_store import TransactionsStore

    with mock.patch("engine.advisory.ProcessingEngine") as MockPE, \
         mock.patch("engine.advisory.ForecastingEngine") as MockFE, \
         mock.patch("engine.advisory.GarchVolatilityEstimator") as MockG, \
         mock.patch("engine.advisory.StrategyEngine") as MockSE:
        MockPE.return_value.calculate_technical_metrics.return_value = {symbol: _MOCK_TECH}
        MockFE.return_value.generate_forecast.return_value = {"Forecast_30": 110.0}
        MockG.return_value.estimate_gjr_garch_volatility.return_value = 0.18
        MockG.return_value.estimate_gjr_garch_volatility_term_structure.return_value = {
            h: 0.18 for h in (1, 10, 30, 60, 90)
        }
        MockSE.return_value.evaluate_security.return_value = {
            "Action Signal": signal, "Score": 70, "Kelly Target": 0.02,
        }
        return evaluate(
            symbol, position=position, market=market, snapshot=_make_account_snapshot(),
            macro_dto=None, transactions_store=TransactionsStore(db_url="sqlite:///:memory:"),
            persist_forecast=False, **kw,
        )


def _market_with_close_equal_quote():
    bars = _make_bars(252, 100.0)
    close = float(bars["Close"].iloc[-1])
    return _make_market_provider(price=close, bars=bars), close, bars


class TestEvaluateBarClose:
    def test_outside_set_makes_zero_quote_calls_and_labels_bar_close(self):
        market, close, bars = _market_with_close_equal_quote()
        rec = _evaluate(market, live_quote=False)
        assert market.get_latest_quote.call_count == 0
        assert rec.price_source == "bar_close"
        assert rec.price_as_of == str(bars.index[-1].date())

    def test_default_takes_the_live_quote(self):
        market, _close, _bars = _market_with_close_equal_quote()
        rec = _evaluate(market)
        assert market.get_latest_quote.call_count == 1
        assert rec.price_source == "live_quote"
        assert rec.price_as_of is None

    def test_score_invariance_same_close_as_quote(self):
        """Same inputs, bar close == quote price: identical Recommendation but for price_source."""
        market_a, _c, _b = _market_with_close_equal_quote()
        market_b, _c2, _b2 = _market_with_close_equal_quote()
        live = _evaluate(market_a)
        bar = _evaluate(market_b, live_quote=False)
        assert bar.price_source == "bar_close" and live.price_source == "live_quote"
        neutral = dict(price_source="x", price_as_of=None)
        # repr, not ==: key_indicators holds NaN (unmeasured) values, and NaN != NaN.
        assert repr(dataclasses.replace(live, **neutral)) == repr(dataclasses.replace(bar, **neutral))
        assert bar.data_quality == live.data_quality
        assert bar.conviction == live.conviction

    def test_no_bar_close_falls_back_to_live_quote(self):
        market = _make_market_provider(price=100.0, bars=_make_bars(252, 100.0))
        bad = _make_bars(252, 100.0)
        bad.iloc[-1, bad.columns.get_loc("Close")] = float("nan")
        market.get_intraday_bars.return_value = bad
        rec = _evaluate(market, live_quote=False)
        assert market.get_latest_quote.call_count == 1
        assert rec.price_source == "live_quote"

    def test_failed_quote_that_falls_back_to_bar_close_is_labelled_honestly(self):
        market = _make_market_provider(price=100.0, quote_raise=True, bars=_make_bars(252, 100.0))
        rec = _evaluate(market)
        assert rec.price_source == "bar_close"
        assert rec.data_quality == "PARTIAL"  # quote_unavailable, as before

    def test_no_price_at_all_is_an_unavailable_fallback_hold(self):
        market = _make_market_provider(price=0.0, quote_raise=True, bars_raise=True)
        rec = _evaluate(market, live_quote=False)
        assert rec.action == "HOLD" and rec.price_source == "unavailable"


def _held(symbol):
    return _StubPortfolioPosition(
        symbol=symbol, quantity=10.0, average_cost=100.0, current_price=120.0, market_value=1200.0,
        unrealized_pl=200.0, unrealized_pl_pct=20.0, dividends_received=0.0, name=symbol,
    )


def _market_without_latest_close(price=100.0, **kw):
    bars = _make_bars(252, 100.0)
    bars.iloc[-1, bars.columns.get_loc("Close")] = float("nan")
    return _make_market_provider(price=price, bars=bars, **kw)


class TestNoPriceIsAHold:
    """No finite positive price is a HOLD. NaN used to pass the guard and keep the "live_quote" label."""

    @staticmethod
    def _assert_hold(rec):
        assert (rec.action, rec.suggested_position_pct, rec.price_source) == ("HOLD", 0.0, "unavailable")

    @pytest.mark.parametrize("live_quote", [True, False])
    @pytest.mark.parametrize("held", [False, True])
    def test_failed_quote_and_missing_latest_close(self, held, live_quote):
        market = _market_without_latest_close(quote_raise=True)
        position = _held("TEST") if held else None
        self._assert_hold(_evaluate(market, position=position, live_quote=live_quote))

    @pytest.mark.parametrize("live_quote", [True, False])
    @pytest.mark.parametrize("bad", [float("nan"), float("inf")])
    def test_non_finite_quote_and_missing_latest_close(self, bad, live_quote):
        self._assert_hold(_evaluate(_market_without_latest_close(price=bad), live_quote=live_quote))

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), -5.0])
    def test_unusable_quote_uses_the_bar_close_and_says_so(self, bad):
        rec = _evaluate(_make_market_provider(price=bad, bars=_make_bars(252, 100.0)))
        assert rec.price_source == "bar_close"
        assert rec.data_quality == "PARTIAL"


# ---------------------------------------------------------------------------
# The live-quote set
# ---------------------------------------------------------------------------

def _df(rows: Dict[str, str]) -> pd.DataFrame:
    return pd.DataFrame({"Symbol": list(rows), "Action Signal": list(rows.values())})


@pytest.fixture
def out(tmp_path, monkeypatch):
    monkeypatch.setattr(aq, "paper_held_symbols", lambda: {"PAPR"})
    return tmp_path


def _compute(out, **over):
    kw = dict(snapshot_known=True, main_positions={"HELD": 1}, agentic_positions={"AGEN": 1},
              dashboard_df=_df({"HELD": "HOLD", "BUYME": "STRONG BUY", "TRIM": "RISK REDUCE",
                                "FLAT": "HOLD", "BLANK": "", "LAST": "HOLD", "QUEUED": "HOLD"}),
              output_dir=out)
    kw.update(over)
    return aq.compute_live_quote_set(**kw)


def _seed(out, last=("LAST",), queue=("QUEUED",)):
    aq.save_last_cycle_candidates(out, last)
    (out / "execution_queue.json").write_text(json.dumps({"intents": [{"symbol": s} for s in queue]}))


class TestQuoteSetComposition:
    def test_union_of_held_pipeline_last_cycle_and_queue(self, out):
        _seed(out)
        qs = _compute(out)
        # TRIM's RISK REDUCE is sell-side on a name nobody holds: no order can use its quote.
        assert qs.live == {"HELD", "AGEN", "PAPR", "BUYME", "LAST", "QUEUED"}
        assert (qs.held, qs.pipeline_actionable, qs.last_cycle, qs.queue) == (3, 1, 1, 1)
        assert "FLAT" not in qs.live and "BLANK" not in qs.live

    def test_missing_queue_file_is_an_empty_queue_not_an_error(self, out):
        aq.save_last_cycle_candidates(out, ["LAST"])
        assert _compute(out).live is not None

    @pytest.mark.parametrize("breaker", ["no_last_file", "stale_last", "corrupt_queue", "no_action_column",
                                         "no_snapshot", "bad_holdings"])
    def test_unreadable_input_fails_open_with_one_warning(self, out, breaker, caplog, monkeypatch):
        _seed(out)
        over: Dict[str, Any] = {}
        if breaker == "no_last_file":
            (out / aq.LAST_CANDIDATES_FILENAME).unlink()
        elif breaker == "stale_last":
            p = out / aq.LAST_CANDIDATES_FILENAME
            doc = json.loads(p.read_text())
            doc["written_at_epoch"] = time.time() - aq.LAST_CANDIDATES_MAX_AGE_SECONDS - 60
            p.write_text(json.dumps(doc))
        elif breaker == "corrupt_queue":
            (out / "execution_queue.json").write_text("{not json")
        elif breaker == "no_action_column":
            over["dashboard_df"] = pd.DataFrame({"Symbol": ["HELD"]})
        elif breaker == "no_snapshot":
            over["snapshot_known"] = False
        elif breaker == "bad_holdings":
            monkeypatch.setattr("execution.agentic_holdings.read_held_symbols", lambda *_a, **_k: None)
        with caplog.at_level("WARNING", logger="ProductionPipeline"):
            qs = _compute(out, **over)
        assert qs.live is None  # None = quote everyone
        warnings = [r for r in caplog.records if "Advisory live quotes" in r.getMessage()]
        assert len(warnings) == 1


# ---------------------------------------------------------------------------
# AdvisoryOverlayStep wiring
# ---------------------------------------------------------------------------

def _step_ctx(symbols: List[str], signals: Dict[str, str], *, synthetic: bool = False):
    from pipeline.context import RunContext

    ctx = RunContext(
        force_account=False, started_at=datetime.now(timezone.utc), watchlist_file="watchlist.txt",
        fetch_account_snapshot_fn=lambda **_kw: None, build_macro_dto_fn=lambda: None,
        get_provider_fn=lambda: None, fetch_bars_fn=lambda symbols, market: {},
        build_context_extras_fn=lambda symbols, bars, macro_dto: {},
        advisory_evaluate_fn=lambda **_kw: None,
    )
    ctx.symbols = list(symbols)
    snap = mock.MagicMock()
    snap.positions = {}
    snap.total_equity = 100_000.0
    snap.buying_power = 10_000.0
    ctx.snapshot = snap
    ctx.macro_dto = None
    ctx.dashboard_df = pd.DataFrame({"Symbol": symbols, "Action Signal": [signals[s] for s in symbols]})
    if synthetic:
        ctx.context_extras["data_is_synthetic"] = True
    return ctx


@pytest.fixture
def step_env(tmp_path, monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(settings, "ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY", True, raising=False)
    monkeypatch.setattr(aq, "paper_held_symbols", lambda: set())
    monkeypatch.setattr("data.market_data.get_provider", lambda: object())
    calls: Dict[str, Any] = {}
    actions = {"BUYME": "BUY"}

    def _evaluate(**kw):
        from engine.advisory import Recommendation

        calls[kw["symbol"]] = kw.get("live_quote", True)
        return Recommendation(symbol=kw["symbol"], action=actions.get(kw["symbol"], "HOLD"), strategy="t",
                              conviction=0.5, rationale="r", suggested_position_pct=0.0, forecast=None,
                              key_indicators={}, data_quality="OK")

    monkeypatch.setattr("engine.advisory.evaluate", _evaluate)
    return tmp_path, calls


class TestStepWiring:
    SIGNALS = {"BUYME": "BUY", "FLAT": "HOLD", "LAST": "HOLD"}

    def test_only_outside_symbols_get_live_quote_false_and_last_cycle_is_saved(self, step_env):
        from pipeline.production_steps import AdvisoryOverlayStep

        tmp, calls = step_env
        _seed(tmp)
        ctx = _step_ctx(list(self.SIGNALS), self.SIGNALS)
        AdvisoryOverlayStep().run(ctx)
        assert calls == {"BUYME": True, "FLAT": False, "LAST": True}
        assert aq.read_last_cycle_candidates(tmp) == {"BUYME"}  # non-HOLD advisory rec of THIS cycle

    def test_unreadable_input_quotes_everyone_and_keeps_old_call_shape(self, step_env):
        from pipeline.production_steps import AdvisoryOverlayStep

        tmp, calls = step_env  # no last-cycle file: fail open
        AdvisoryOverlayStep().run(_step_ctx(list(self.SIGNALS), self.SIGNALS))
        assert calls == {"BUYME": True, "FLAT": True, "LAST": True}

    def test_setting_false_is_the_old_behaviour(self, step_env, monkeypatch):
        from pipeline.production_steps import AdvisoryOverlayStep
        from settings import settings

        tmp, calls = step_env
        _seed(tmp)
        monkeypatch.setattr(settings, "ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY", False, raising=False)
        before = (tmp / aq.LAST_CANDIDATES_FILENAME).read_text()
        AdvisoryOverlayStep().run(_step_ctx(list(self.SIGNALS), self.SIGNALS))
        assert calls == {"BUYME": True, "FLAT": True, "LAST": True}
        assert (tmp / aq.LAST_CANDIDATES_FILENAME).read_text() == before  # untouched

    def test_synthetic_cycle_does_not_write_the_last_cycle_file(self, step_env):
        from pipeline.production_steps import AdvisoryOverlayStep

        tmp, _calls = step_env
        AdvisoryOverlayStep().run(_step_ctx(list(self.SIGNALS), self.SIGNALS, synthetic=True))
        assert not (tmp / aq.LAST_CANDIDATES_FILENAME).exists()

    def test_abandoned_cycle_does_not_write_the_last_cycle_file(self, step_env):
        from pipeline.cycle_abandon import mark_cycle_abandoned
        from pipeline.production_steps import AdvisoryOverlayStep

        tmp, _calls = step_env
        ctx = _step_ctx(list(self.SIGNALS), self.SIGNALS)
        mark_cycle_abandoned(ctx, "test")
        AdvisoryOverlayStep().run(ctx)
        assert not (tmp / aq.LAST_CANDIDATES_FILENAME).exists()


# ---------------------------------------------------------------------------
# Queue: informational only; nothing that places an order depends on the advisory price
# ---------------------------------------------------------------------------

def _queue(rec, monkeypatch):
    monkeypatch.setattr(qb, "_max_notional", lambda: 5000.0)
    monkeypatch.setattr(qb, "_limit_buffer_bps", lambda: 25)
    return qb.build_execution_queue(_rr([rec]), mode="review", now=_RTH, macro_dto=_calm_macro())["intents"][0]


class TestQueuePriceSource:
    def test_price_source_and_bar_date_are_carried(self, monkeypatch):
        i = _queue(_advisory_rec("AAPL", "BUY", price_source="bar_close", price_as_of="2026-06-29"), monkeypatch)
        assert i["context"]["price_source"] == "bar_close"
        assert i["context"]["price_as_of"] == "2026-06-29"
        assert tuple(i["context"].keys()) == qb.CONTEXT_KEYS

    def test_live_rec_says_live_quote(self, monkeypatch):
        i = _queue(_advisory_rec("AAPL", "BUY"), monkeypatch)
        assert i["context"]["price_source"] == "live_quote" and i["context"]["price_as_of"] is None

    @pytest.mark.parametrize("action", ["BUY", "SELL"])
    def test_order_fields_do_not_depend_on_the_advisory_price(self, action, monkeypatch):
        """qty, target_notional, limit_price, order type, the gate's own verdict and
        client_order_id are the same whether the advisory priced the symbol from a live quote
        or a (different) bar close. Besides the context price fields, only the placeability
        reason moves: since batch review 16 a bar-close decision carries
        ``decision_price_not_live`` and is never allow_place (here: review mode, so neither is)."""
        live = _advisory_rec("NVDA", action)
        # A different advisory price shows up only as forecast_30d_pct (and so decision_price).
        bar = _advisory_rec("NVDA", action, price_source="bar_close", price_as_of="2026-06-26",
                            key_indicators={**live.key_indicators, "forecast_30d_pct": 0.09})
        a, b = _queue(live, monkeypatch), _queue(bar, monkeypatch)
        assert a["context"]["decision_price"] != b["context"]["decision_price"]
        price_fields = {"decision_price", "forecast_30d_pct", "price_source", "price_as_of"}
        strip = lambda i: {**{k: v for k, v in i.items() if k not in ("context", "gate_reasons")},  # noqa: E731
                           "context": {k: v for k, v in i["context"].items() if k not in price_fields}}
        assert strip(a) == strip(b)
        assert a["limit_price"] is None and b["limit_price"] is None
        not_live = [r for r in b["gate_reasons"] if r.startswith("decision_price_not_live")]
        assert not_live == ["decision_price_not_live: price_source=bar_close"]
        assert not [r for r in a["gate_reasons"] if r.startswith("decision_price_not_live")]
        assert [r for r in a["gate_reasons"]] == [r for r in b["gate_reasons"] if r not in not_live]

    def test_composed_source_file_keeps_price_source(self, tmp_path):
        from execution.compose import read_source, write_advisory_source

        write_advisory_source([_advisory_rec("AAPL", "BUY", price_source="bar_close", price_as_of="2026-06-29")],
                              output_dir=tmp_path)
        tgt = read_source("advisory", output_dir=tmp_path).targets[0]
        assert tgt["context"]["price_source"] == "bar_close"


# ---------------------------------------------------------------------------
# Batch review 15: a first-time actionable name is never queued on a bar close
# ---------------------------------------------------------------------------

def _priced_evaluate(monkeypatch, actions, *, unavailable=()):
    """An evaluate double that honours ``live_quote`` the way engine.advisory does:
    bar close when False, live quote otherwise; ``unavailable`` symbols get the
    no-price fallback HOLD."""
    calls: List[Dict[str, Any]] = []

    def _evaluate(**kw):
        from engine.advisory import Recommendation

        calls.append({"symbol": kw["symbol"], "live_quote": kw.get("live_quote", True),
                      "persist_forecast": kw.get("persist_forecast", True)})
        if kw["symbol"] in unavailable:
            source, action = "unavailable", "HOLD"
        else:
            source = "live_quote" if kw.get("live_quote", True) else "bar_close"
            action = actions.get(kw["symbol"], "HOLD")
        return Recommendation(symbol=kw["symbol"], action=action, strategy="t", conviction=0.5,
                              rationale="r", suggested_position_pct=0.0, forecast=None,
                              key_indicators={}, data_quality="OK", price_source=source)

    monkeypatch.setattr("engine.advisory.evaluate", _evaluate)
    return calls


class TestBatchReview15:
    SIGNALS = {"BUYME": "BUY", "FLAT": "HOLD", "LAST": "HOLD", "NEWBUY": "HOLD"}

    def test_br15_001_first_time_buy_outside_set_is_re_priced_live(self, step_env, monkeypatch):
        """NEWBUY is not held, not pipeline-actionable, not last cycle, not queued, so it is
        bar-priced; the advisory rates it BUY. Its rec must end up on a live quote (the
        queue's decision_price feeds the agentic drift veto)."""
        from pipeline.production_steps import AdvisoryOverlayStep

        tmp, _ = step_env
        _seed(tmp)
        calls = _priced_evaluate(monkeypatch, {"BUYME": "BUY", "NEWBUY": "BUY"})
        ctx = _step_ctx(list(self.SIGNALS), self.SIGNALS)
        AdvisoryOverlayStep().run(ctx)
        newbuy = [c for c in calls if c["symbol"] == "NEWBUY"]
        assert [c["live_quote"] for c in newbuy] == [False, True]
        assert newbuy[1]["persist_forecast"] is False  # the first pass already persisted
        recs = {r.symbol: r for r in ctx.recommendations}
        assert recs["NEWBUY"].price_source == "live_quote"
        # A HOLD outside the set is still bar-priced and evaluated once (the saving stays).
        assert [c["live_quote"] for c in calls if c["symbol"] == "FLAT"] == [False]
        assert recs["FLAT"].price_source == "bar_close"

    def test_br15_002_fallback_hold_keeps_last_cycle_membership(self, step_env, monkeypatch):
        """LAST was a candidate last cycle; this cycle its quote failed and there was no bar
        (fallback HOLD, price_source 'unavailable'). It must stay in the candidate file."""
        from pipeline.production_steps import AdvisoryOverlayStep

        tmp, _ = step_env
        _seed(tmp)
        _priced_evaluate(monkeypatch, {"BUYME": "BUY"}, unavailable=("LAST",))
        AdvisoryOverlayStep().run(_step_ctx(list(self.SIGNALS), self.SIGNALS))
        assert aq.read_last_cycle_candidates(tmp) == {"BUYME", "LAST"}


class TestBuySideOnly:
    """2026-12-01: 129 of 235 symbols carried RISK REDUCE and 109 of them were unheld; each
    bought a live quote no order could use. Sell-side labels now count only through held."""

    @pytest.mark.parametrize("label,expected", [
        ("BUY", True), ("STRONG BUY", True), (" buy ", True), ("ACCUMULATE", True),
        ("HOLD", False), ("", False), ("nan", False), ("None", False),
        ("SELL", False), ("STRONG SELL", False), ("RISK REDUCE", False), ("risk reduce", False),
        ("REDUCE", False), ("TRIM", False), ("EXIT", False),
    ])
    def test_is_buy_side(self, label, expected):
        assert aq.is_buy_side(label) is expected

    def test_held_sell_side_symbol_stays_live(self, out):
        _seed(out, last=(), queue=())
        qs = _compute(out, dashboard_df=_df({"HELD": "RISK REDUCE", "PAPR": "SELL", "AGEN": "RISK REDUCE",
                                             "LOOSE": "RISK REDUCE"}))
        assert qs.live == {"HELD", "AGEN", "PAPR"}
        assert qs.pipeline_actionable == 0

    def test_advisory_sell_is_not_saved_as_a_last_cycle_candidate(self, step_env, monkeypatch):
        from pipeline.production_steps import AdvisoryOverlayStep

        tmp, _ = step_env
        _seed(tmp)
        signals = {"BUYME": "BUY", "DUMP": "HOLD", "FLAT": "HOLD"}
        _priced_evaluate(monkeypatch, {"BUYME": "BUY", "DUMP": "SELL"})
        AdvisoryOverlayStep().run(_step_ctx(list(signals), signals))
        assert aq.read_last_cycle_candidates(tmp) == {"BUYME"}

    def test_unheld_sell_on_bar_close_is_not_re_priced(self, step_env, monkeypatch):
        """br15-001 re-prices a first-time actionable rec live. An unheld SELL can never be
        queued, so it keeps its bar close and is evaluated once."""
        from pipeline.production_steps import AdvisoryOverlayStep

        tmp, _ = step_env
        _seed(tmp)
        signals = {"BUYME": "BUY", "DUMP": "HOLD"}
        calls = _priced_evaluate(monkeypatch, {"BUYME": "BUY", "DUMP": "SELL"})
        ctx = _step_ctx(list(signals), signals)
        AdvisoryOverlayStep().run(ctx)
        assert [c["live_quote"] for c in calls if c["symbol"] == "DUMP"] == [False]
        assert {r.symbol: r for r in ctx.recommendations}["DUMP"].price_source == "bar_close"

    def test_held_sell_on_bar_close_is_still_re_priced(self, step_env, monkeypatch):
        """A held name is in the live set, so a bar-close SELL on it means the set could not
        see it (e.g. held in the snapshot only after the set was built). Re-price it."""
        from pipeline.production_steps import AdvisoryOverlayStep

        tmp, _ = step_env
        _seed(tmp)
        signals = {"BUYME": "BUY", "OWNED": "HOLD"}
        calls = _priced_evaluate(monkeypatch, {"BUYME": "BUY", "OWNED": "SELL"})
        ctx = _step_ctx(list(signals), signals)
        monkeypatch.setattr(aq, "compute_live_quote_set",
                            lambda **kw: aq.QuoteSet(live={"BUYME"}))
        ctx.snapshot.positions = {"OWNED": mock.MagicMock()}
        AdvisoryOverlayStep().run(ctx)
        assert [c["live_quote"] for c in calls if c["symbol"] == "OWNED"] == [False, True]
