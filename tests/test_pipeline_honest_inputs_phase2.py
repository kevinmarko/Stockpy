"""tests/test_pipeline_honest_inputs_phase2.py

Phase 2 of ``.claude/scoring_parity_and_input_defaults_implementation_plan.md``
("honest inputs on the paper pipeline"). Every test shows the OLD behaviour
next to the NEW one, so the decision change is explicit:

* reason A -- missing Aroon / MACD / RS were filled with 0.0 and scored as
  bearish readings; now NaN ("not measured", 0 points) on both scoring paths;
* the core-input coverage floor (``signals/aggregator.py``): too few measured
  core technical inputs -> HOLD (insufficient data), identically on
  ``aggregate()`` and ``aggregate_vectorized()``;
* reason A2 / SMA_200 -- short-history 0.0 values upstream are NaN now
  (``trend_indicators.py``, ``processing_engine.py``), with lookahead checks;
* reason B / C1 -- one input builder, one price, one context for the
  StrategyEvalStep vectorized path and its per-ticker fallback;
* portfolio heat from the real paper book instead of a $10,000 per row;
* the paper cold-start probe refuses a BUY whose GARCH vol is unmeasured.
"""
from __future__ import annotations

import asyncio
import math
from datetime import datetime
from unittest import mock

import numpy as np
import pandas as pd
import pytest

import signals.aggregator as agg_mod
from signals import global_registry, SignalAggregator
from signals.aggregator import (
    INSUFFICIENT_DATA_SCORE,
    INSUFFICIENT_DATA_TEXT,
    core_input_coverage,
)
from tests.test_signal_module_contracts import _realistic_row, _signal_context

from tests._offline_network_guard import block_external_network  # noqa: F401  (fixture)

# Hermetic: this module reaches SEC EDGAR / Yahoo / Wikipedia only by accident (see
# tests/_offline_network_guard.py); fail those calls like a blocked network does.
pytestmark = pytest.mark.usefixtures("block_external_network")

# The inputs reason A used to fill with 0.0 (and Aroon Up, the aroon_trend
# fallback), plus the timeseries_momentum inputs -- all four core groups.
_CORE_KEYS = ("aroon_osc", "trend_strength", "macd_line", "macd_signal",
              "relative_strength", "ROC_12M", "roc_12m")


@pytest.fixture(autouse=True)
def _no_disabled_modules(monkeypatch):
    monkeypatch.setattr("settings.settings.DISABLED_SIGNAL_MODULES", [])
    monkeypatch.setattr("settings.settings.REGIME_SIGNAL_WEIGHTS", {})


def _row(symbol: str = "TEST", **overrides) -> pd.Series:
    r = _realistic_row().copy()
    r["Symbol"] = symbol
    r["ticker"] = symbol
    # The vectorized fundamentals columns StrategyEvalStep's builder takes
    # from the same DTO the per-row path reads (context.fundamentals).
    fund = _signal_context().fundamentals
    r["graham_number"] = fund.graham_number
    r["dividend_yield"] = fund.dividend_yield
    r["is_dividend_sustainable"] = fund.is_dividend_sustainable
    for k, v in overrides.items():
        r[k] = v
    return r


def _all_core_missing(symbol: str = "TEST", fill=np.nan) -> pd.Series:
    """The "all technicals missing" row: NaN now, ``fill`` (0.0) before."""
    r = _row(symbol)
    for k in _CORE_KEYS:
        r[k] = fill
    # Before Phase 2 the vectorized builder filled the oscillator/MACD/RS
    # with 0.0 but Aroon Up with 50.0 and ROC_12M was NaN already (Phase 0).
    if not (isinstance(fill, float) and math.isnan(fill)):
        r["trend_strength"] = 50.0
        r["ROC_12M"] = np.nan
        r["roc_12m"] = np.nan
    return r


# ---------------------------------------------------------------------------
# Coverage floor
# ---------------------------------------------------------------------------

class TestCoverageFloor:
    def test_all_technicals_missing_old_fill_risk_reduce_new_hold_insufficient_data(self):
        ctx = _signal_context()
        agg = SignalAggregator(global_registry)
        # OLD: the 0.0 fills scored choppy -15, MACD bearish -15, RS -10.
        old_score = agg.aggregate(_all_core_missing(fill=0.0), ctx)[0]
        old_outputs = agg.aggregate(_all_core_missing(fill=0.0), ctx)[4]
        assert old_outputs["aroon_trend"].score == pytest.approx(-1.0)
        assert old_outputs["macd_momentum"].score == pytest.approx(-1.0)
        assert old_outputs["relative_strength"].score == pytest.approx(-1.0)
        # NEW: NaN kept -> every core group unmeasured -> neutral HOLD.
        new = agg.aggregate(_all_core_missing(), ctx)
        assert new[0] == INSUFFICIENT_DATA_SCORE == 50.0
        assert new[2][0].startswith(INSUFFICIENT_DATA_TEXT)
        assert new[1][0].startswith(INSUFFICIENT_DATA_TEXT)
        assert old_score - new[0] <= -10.0  # the fabricated bearish points are gone
        assert set(agg.last_insufficient_data["TEST"]) == {
            "aroon_trend", "macd_momentum", "relative_strength", "timeseries_momentum",
        }

    def test_floor_is_needed_missing_data_would_otherwise_buy(self, monkeypatch):
        """Without the floor the honest NaN row scores on macro/value alone;
        the floor holds it at 50 whatever that raw score is."""
        ctx = _signal_context()
        agg = SignalAggregator(global_registry)
        monkeypatch.setattr(agg_mod, "MIN_CORE_COVERAGE_FRACTION", 0.0)
        raw = agg.aggregate(_all_core_missing(), ctx)[0]
        monkeypatch.setattr(agg_mod, "MIN_CORE_COVERAGE_FRACTION", 0.5)
        floored = agg.aggregate(_all_core_missing(), ctx)[0]
        assert raw != floored and floored == 50.0
        assert raw >= 55.0  # this fixture: a BUY made of missing data

    @pytest.mark.parametrize("n_measured,floored", [(0, True), (1, True), (2, False), (3, False), (4, False)])
    def test_threshold_is_two_of_four_core_groups(self, n_measured, floored):
        groups = [
            {"aroon_osc": np.nan, "trend_strength": np.nan},
            {"macd_line": np.nan, "macd_signal": np.nan},
            {"relative_strength": np.nan},
            {"ROC_12M": np.nan},
        ]
        overrides = {}
        for g in groups[n_measured:]:
            overrides.update(g)
        ctx = _signal_context()
        agg = SignalAggregator(global_registry)
        score = agg.aggregate(_row(**overrides), ctx)[0]
        assert (score == 50.0 and "TEST" in agg.last_insufficient_data) is floored
        if not floored:
            assert agg.last_insufficient_data == {}

    def test_aroon_up_alone_counts_as_a_measured_trend(self):
        ctx = _signal_context()
        cov = core_input_coverage(
            pd.DataFrame([_row(aroon_osc=np.nan, trend_strength=70.0, relative_strength=np.nan,
                               ROC_12M=np.nan)], index=["X"]),
            global_registry, ctx.macro,
        )
        assert cov == {}  # trend (Aroon Up) + MACD = 2 of 4

    def test_absent_keys_count_as_not_measured(self):
        ctx = _signal_context()
        row = _row().drop(labels=[k for k in _CORE_KEYS if k in _row().index] + ["GARCH_Vol", "garch_vol"])
        assert SignalAggregator(global_registry).aggregate(row, ctx)[0] == 50.0

    def test_disabled_core_modules_are_not_counted(self, monkeypatch):
        ctx = _signal_context()
        monkeypatch.setattr(
            "settings.settings.DISABLED_SIGNAL_MODULES",
            ["macd_momentum", "relative_strength", "timeseries_momentum"],
        )
        row = _row(macd_line=np.nan, macd_signal=np.nan, relative_strength=np.nan, ROC_12M=np.nan)
        # 1 applicable group (aroon), measured -> passes (ceil(0.5 * 1) = 1).
        agg = SignalAggregator(global_registry)
        agg.aggregate(row, ctx)
        assert agg.last_insufficient_data == {}
        assert core_input_coverage(pd.DataFrame([row], index=["X"]), global_registry, ctx.macro) == {}
        monkeypatch.setattr(
            "settings.settings.DISABLED_SIGNAL_MODULES",
            ["aroon_trend", "macd_momentum", "relative_strength", "timeseries_momentum"],
        )
        # No core module applicable -> the floor does not apply at all.
        assert core_input_coverage(
            pd.DataFrame([_all_core_missing()], index=["X"]), global_registry, ctx.macro
        ) == {}

    def test_row_and_vectorized_paths_floor_the_same_tickers_identically(self):
        ctx = _signal_context()
        rows = {
            "FULL": _row("FULL"),
            "SPYX": _row("SPYX", relative_strength=np.nan),
            "ONE": _row("ONE", macd_line=np.nan, macd_signal=np.nan, relative_strength=np.nan,
                        ROC_12M=np.nan),
            "NONE": _all_core_missing("NONE"),
        }
        df = pd.DataFrame(list(rows.values()), index=list(rows))
        vec_agg = SignalAggregator(global_registry)
        vec = vec_agg.aggregate_vectorized(df, ctx)
        assert set(vec_agg.last_insufficient_data) == {"ONE", "NONE"}
        for sym, row in rows.items():
            row_agg = SignalAggregator(global_registry)
            r = row_agg.aggregate(row, ctx)
            assert r[0] == pytest.approx(vec[sym][0], abs=1e-9), sym
            assert r[2][:1] == vec[sym][2][:1], sym
            assert r[1][:1] == vec[sym][1][:1], sym
            assert set(row_agg.last_insufficient_data) == ({sym} if sym in ("ONE", "NONE") else set())

    def test_floored_ticker_is_hold_never_buy_or_risk_reduce_through_strategy_engine(self):
        from strategy_engine import StrategyEngine
        from transactions_store import TransactionsStore

        ctx = _signal_context()
        se = StrategyEngine(transactions_store=TransactionsStore(db_url="sqlite:///:memory:"))
        out = se.evaluate_security(
            bar=ctx.bar, fundamentals=ctx.fundamentals, macro=ctx.macro,
            forecast_price=float("nan"), trend_strength=float("nan"),
            macd_line=float("nan"), macd_signal=float("nan"), aroon_osc=float("nan"),
            relative_strength=float("nan"), roc_12m=float("nan"), garch_vol=float("nan"),
            sma_200=float("nan"),
        )
        assert out["Action Signal"] == "HOLD"
        assert out["Score"] == 50
        assert INSUFFICIENT_DATA_TEXT in out["Strategy Explainer Notes"]


# ---------------------------------------------------------------------------
# Reason A on the module level: NaN is 0, the old 0.0 was a bearish reading
# ---------------------------------------------------------------------------

class TestMissingInputsScoreZeroNotBearish:
    def test_spy_missing_rs_is_zero_not_minus_ten(self):
        ctx = _signal_context()
        agg = SignalAggregator(global_registry)
        old = agg.aggregate(_row(relative_strength=0.0), ctx)[4]["relative_strength"]
        new = agg.aggregate(_row(relative_strength=np.nan), ctx)[4]["relative_strength"]
        assert old.score == pytest.approx(-1.0) and "Underperforming" in old.explanation
        assert new.score == 0.0

    def test_missing_oscillator_falls_back_to_aroon_up_per_documented_spec(self):
        ctx = _signal_context()
        agg = SignalAggregator(global_registry)
        old = agg.aggregate(_row(aroon_osc=0.0, trend_strength=70.0), ctx)[4]
        new = agg.aggregate(_row(aroon_osc=np.nan, trend_strength=70.0), ctx)[4]
        assert old["aroon_trend"].score == pytest.approx(-1.0)  # "choppy -15"
        assert new["aroon_trend"].score == pytest.approx(10.0 / 15.0)  # Aroon Up >= 50
        # MACD is scored only with a measured oscillator (module spec).
        assert old["macd_momentum"].score != 0.0
        assert new["macd_momentum"].score == 0.0

    def test_missing_macd_is_zero_not_bearish_crossover(self):
        ctx = _signal_context()
        agg = SignalAggregator(global_registry)
        old = agg.aggregate(_row(macd_line=0.0, macd_signal=0.0), ctx)[4]["macd_momentum"]
        new = agg.aggregate(_row(macd_line=np.nan, macd_signal=np.nan), ctx)[4]["macd_momentum"]
        assert old.score == pytest.approx(-1.0)
        assert new.score == 0.0

    def test_short_history_sma200_no_fabricated_rsi2_uptrend(self):
        ctx = _signal_context()
        agg = SignalAggregator(global_registry)
        base = dict(RSI_2=4.0, Close=100.0, current_price=100.0, SMA_5=101.0)
        old = agg.aggregate(_row(SMA_200=0.0, **base), ctx)[4]["rsi2_mean_reversion"]
        new = agg.aggregate(_row(SMA_200=np.nan, **base), ctx)[4]["rsi2_mean_reversion"]
        assert old.score > 0.0  # Close > 0 "uptrend"
        assert new.score == 0.0


# ---------------------------------------------------------------------------
# Upstream NaN (A2, SMA_200, ROC) + lookahead
# ---------------------------------------------------------------------------

def _ohlcv(n: int, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.0005, 0.015, n)))
    idx = pd.bdate_range("2024-01-02", periods=n)
    return pd.DataFrame({
        "Open": close * (1 + rng.normal(0, 0.002, n)),
        "High": close * (1 + np.abs(rng.normal(0, 0.01, n))),
        "Low": close * (1 - np.abs(rng.normal(0, 0.01, n))),
        "Close": close,
        "Volume": rng.integers(1_000_000, 5_000_000, n).astype(float),
    }, index=idx)


class TestUpstreamShortHistory:
    def test_trend_indicators_short_history_aroon_is_nan_not_zero(self):
        from trend_indicators import calculate_trend_exit_indicators

        out = calculate_trend_exit_indicators(_ohlcv(15))
        assert math.isnan(out["Aroon_Oscillator"])  # was 0.0 ("choppy -15")
        assert out["Chandelier_Long"] == 0.0  # documented "unavailable" sentinel, unchanged

    def test_trend_indicators_aroon_lookahead_free(self):
        from trend_indicators import calculate_trend_exit_indicators

        full = _ohlcv(120)
        t = 80
        base = calculate_trend_exit_indicators(full.iloc[:t])["Aroon_Oscillator"]
        perturbed = full.copy()
        perturbed.iloc[t:, :4] *= 3.0
        assert calculate_trend_exit_indicators(perturbed.iloc[:t])["Aroon_Oscillator"] == base

    def test_processing_engine_short_history_sma200_and_roc_are_nan(self):
        from processing_engine import ProcessingEngine

        res = ProcessingEngine().calculate_technical_metrics({"NEW": _ohlcv(60)})["NEW"]
        for key in ("SMA_200", "ROC_12M", "ROC_6M", "Momentum_Vol_Scaled"):
            assert math.isnan(res[key]), key  # each was 0.0 (SMA_200 0 -> fake uptrend)
        assert math.isfinite(res["Aroon Up"])  # 60 bars measure the 25-bar Aroon

    def test_processing_engine_long_history_values_unchanged(self):
        from processing_engine import ProcessingEngine

        df = _ohlcv(300)
        res = ProcessingEngine().calculate_technical_metrics({"OLD": df})["OLD"]
        expected_sma = float(df["Close"].iloc[-200:].mean())
        expected_roc = float(df["Close"].iloc[-2] / df["Close"].iloc[-254] - 1.0)
        assert abs(res["SMA_200"] - expected_sma) < 1e-5
        assert abs(res["ROC_12M"] - expected_roc) < 1e-5

    def test_processing_engine_sma200_roc_lookahead_free(self):
        from processing_engine import ProcessingEngine

        full = _ohlcv(320)
        t = 280
        a = ProcessingEngine().calculate_technical_metrics({"X": full.iloc[:t]})["X"]
        perturbed = full.copy()
        perturbed.iloc[t:, :4] *= 0.5
        b = ProcessingEngine().calculate_technical_metrics({"X": perturbed.iloc[:t]})["X"]
        for key in ("SMA_200", "ROC_12M", "ROC_6M", "Aroon Up", "Aroon Oscillator"):
            assert a[key] == b[key], key


# ---------------------------------------------------------------------------
# One input builder / one price / one context (StrategyEvalStep)
# ---------------------------------------------------------------------------

class TestSharedInputBuilder:
    def _dash(self):
        return pd.DataFrame([
            {"Symbol": "AAA", "Price": 10.0, "Aroon Oscillator": np.nan, "Aroon Up": 70.0,
             "MACD_Line": np.nan, "MACD_Signal": np.nan, "RS vs SPY": np.nan, "SMA_200": np.nan,
             "SMA_5": np.nan, "RSI": np.nan, "RSI_2": np.nan, "GARCH_Vol": 0.3, "ROC_12M": 0.1},
            {"Symbol": "BBB", "Price": np.nan, "Aroon Oscillator": 60.0, "Aroon Up": 80.0,
             "MACD_Line": 1.0, "MACD_Signal": 0.5, "RS vs SPY": 0.2, "SMA_200": 9.0,
             "SMA_5": 9.5, "RSI": 40.0, "RSI_2": 20.0, "GARCH_Vol": 0.2, "ROC_12M": 0.2},
        ])

    def test_missing_inputs_stay_nan_and_price_is_the_dashboard_price(self):
        from pipeline.production_steps import _build_scoring_inputs

        inputs, funds = _build_scoring_inputs(self._dash(), {}, {})
        a = inputs.loc["AAA"]
        for col in ("aroon_osc", "macd_line", "macd_signal", "relative_strength", "SMA_200"):
            assert math.isnan(a[col]), col  # each used to be 0.0 in vec_df
        assert a["trend_strength"] == 70.0
        assert a["current_price"] == a["Close"] == 10.0
        assert a["SMA_5"] == 10.0  # filled with the scoring price
        assert a["rsi"] == 50.0 and a["RSI_2"] == 50.0  # documented neutral fill
        assert math.isnan(inputs.loc["BBB", "current_price"])  # not scored
        # No fetched fundamentals: "not reported", never the all-0.0 object.
        assert funds["AAA"].ticker == "AAA" and funds["AAA"].sector == "Unknown"

    def test_per_ticker_kwargs_carry_the_same_values(self):
        from pipeline.production_steps import _build_scoring_inputs, _evaluate_security_kwargs

        inputs, _ = _build_scoring_inputs(self._dash(), {}, {})
        kw = _evaluate_security_kwargs(inputs.loc["BBB"])
        assert kw["aroon_osc"] == 60.0 and kw["macd_line"] == 1.0 and kw["relative_strength"] == 0.2
        assert kw["sma_200"] == 9.0 and kw["trend_strength"] == 80.0
        kw_a = _evaluate_security_kwargs(inputs.loc["AAA"])
        assert math.isnan(kw_a["aroon_osc"]) and math.isnan(kw_a["relative_strength"])
        assert kw_a["sma_5"] == 10.0

    def test_strategy_eval_fallback_equals_vectorized_and_no_spy_penalty(self, monkeypatch):
        """End to end on the parity fixture with SPY missing and a 20-bar
        symbol (MID): the per-ticker fallback scores exactly what the
        vectorized path scores (reasons A, B, C1), no symbol gets the old
        "-10 underperforming" for the missing benchmark, and MID -- RISK
        REDUCE 30 before Phase 2 -- is HOLD (insufficient data)."""
        from scripts import scoring_parity_diff as spd
        from transactions_store import TransactionsStore

        inputs = spd.build_fixture_inputs("spy_missing_short_history")
        with spd.read_only_mode():
            vec = spd.run_pipeline_path(inputs, transactions_store=TransactionsStore(db_url="sqlite:///:memory:"))

            def _raise(self, *a, **k):
                raise RuntimeError("force the per-ticker fallback")

            with monkeypatch.context() as m:
                m.setattr(SignalAggregator, "aggregate_vectorized", _raise)
                tick = spd.run_pipeline_path(inputs, transactions_store=TransactionsStore(db_url="sqlite:///:memory:"))

        for sym in inputs.symbols:
            v, t = vec[sym], tick[sym]
            assert v["scoring_path"] == "vectorized" and t["scoring_path"] == "per_ticker_fallback"
            assert (v["score"], v["signal"], v["price"]) == (t["score"], t["signal"], t["price"]), sym
            rs = (v["modules"].get("relative_strength") or {}).get("contribution")
            assert not rs, (sym, rs)  # was -10.0 for every symbol
        assert vec["MID"]["score"] == 50 and vec["MID"]["signal"] == "HOLD"  # was RISK REDUCE 30
        dash = vec["__frame__"]["dashboard"].set_index("Symbol")
        assert dash.loc["MID", "Action Signal"] == "HOLD"
        assert str(dash.loc["MID", "Advice"]).startswith(INSUFFICIENT_DATA_TEXT)
        assert not str(dash.loc["UPT", "Advice"]).startswith(INSUFFICIENT_DATA_TEXT)


    def test_unavailable_fundamentals_is_the_dto_factory(self):
        from dto_models import FundamentalDataDTO
        from pipeline.production_steps import _unavailable_fundamentals

        dto, ref = _unavailable_fundamentals("aaa"), FundamentalDataDTO.unavailable("aaa")
        assert {k: repr(v) for k, v in vars(dto).items()} == {k: repr(v) for k, v in vars(ref).items()}
        assert dto.is_dividend_sustainable is None and math.isnan(dto.graham_number)

    def test_unscored_ticker_dividend_sustainability_is_unknown_not_zero(self, monkeypatch):
        """A ticker StrategyEvalStep cannot score (no price) gets
        is_dividend_sustainable NaN ("unknown"), not the old 0 ("measured:
        not sustainable"), next to NaN eps/book/graham. A scored ticker keeps
        its DTO's 1 / 0 / NaN."""
        import pipeline.production_steps as ps
        from scripts import scoring_parity_diff as spd
        from transactions_store import TransactionsStore

        orig = ps.ProcessingStep.run

        def _no_price_for_flt(self, ctx):
            orig(self, ctx)
            ctx.dashboard_df.loc[ctx.dashboard_df["Symbol"] == "FLT", "Price"] = np.nan

        monkeypatch.setattr(ps.ProcessingStep, "run", _no_price_for_flt)
        inputs = spd.build_fixture_inputs("realistic")
        with spd.read_only_mode():
            res = spd.run_pipeline_path(inputs, transactions_store=TransactionsStore(db_url="sqlite:///:memory:"))
        assert res["FLT"]["scored"] is False and res["UPT"]["scored"] is True
        dash = res["__frame__"]["dashboard"].set_index("Symbol")
        for col in ("is_dividend_sustainable", "eps_trailing", "book_value", "graham_number"):
            assert math.isnan(float(dash.loc["FLT", col])), col  # was 0 for is_dividend_sustainable
        assert float(dash.loc["UPT", "is_dividend_sustainable"]) in (0.0, 1.0)


# ---------------------------------------------------------------------------
# Portfolio heat from real holdings
# ---------------------------------------------------------------------------

def _universe(var=(0.10, 0.10, 0.01)):
    return pd.DataFrame({
        "Symbol": ["HI1", "HI2", "LOW"],
        "Price": [10.0, 20.0, 50.0],
        "VaR 95": [-v for v in var],
        "Action Signal": ["BUY", "STRONG BUY", "BUY"],
    })


class TestRealPortfolioHeat:
    def test_old_fabricated_10k_halted_on_universe_vars_new_uses_held_book(self):
        from evaluation_engine import EvaluationEngine
        from pipeline.production_steps import _apply_real_position_sizes

        # Heat is open risk over ACCOUNT equity (2026-11; the denominator was
        # Σ position_size). OLD book: $10,000 per universe row = $30,000 of
        # open risk base; in a $30,000 account heat = 2100/30000 = 0.07 -> halt.
        old = _universe()
        old["position_size"] = 10000.0
        old["stop_loss_pct"] = old["VaR 95"].abs()
        old_out = EvaluationEngine(max_portfolio_heat=0.06).evaluate_portfolio(old, account_equity=30_000.0)
        assert old_out["Portfolio_Heat"].iloc[0] == pytest.approx(0.07)
        assert (old_out["Action Signal"] == "AVOID (HEAT LIMIT)").all()

        # NEW: only LOW is held (100 shares x $50) -> 5000 x 0.01 / 5000 = 0.01
        # in a $5,000 account -> no halt.
        new = _universe()
        _apply_real_position_sizes(new, {"LOW": 100.0})
        assert new["position_size"].tolist() == [0.0, 0.0, 5000.0]
        new_out = EvaluationEngine(max_portfolio_heat=0.06).evaluate_portfolio(new, account_equity=5_000.0)
        assert new_out["Portfolio_Heat"].iloc[0] == pytest.approx(0.01)
        assert new_out["Action Signal"].tolist() == ["BUY", "STRONG BUY", "BUY"]

    def test_held_high_var_book_halts_even_when_universe_average_is_low(self):
        from evaluation_engine import EvaluationEngine
        from pipeline.production_steps import _apply_real_position_sizes

        df = _universe(var=(0.10, 0.01, 0.01))  # universe mean 0.04 (old: no halt)
        _apply_real_position_sizes(df, {"HI1": 50.0})
        # HI1: 50 x $10 = $500 at 10% VaR = $50 open risk; $500 account -> 0.10.
        out = EvaluationEngine(max_portfolio_heat=0.06).evaluate_portfolio(df, account_equity=500.0)
        assert out["Portfolio_Heat"].iloc[0] == pytest.approx(0.10)
        assert (out["Action Signal"] == "AVOID (HEAT LIMIT)").all()

    def test_no_holdings_is_measured_zero_heat(self):
        from evaluation_engine import EvaluationEngine
        from pipeline.production_steps import _apply_real_position_sizes

        df = _universe()
        _apply_real_position_sizes(df, {})
        assert EvaluationEngine().evaluate_portfolio(df)["Portfolio_Heat"].iloc[0] == 0.0

    def test_unreadable_holdings_nan_heat_and_halt_not_applied(self):
        """Ledger unreadable (None): heat NaN, and NaN keeps its
        explicit-neutral meaning (no halt; the order-time risk gate applies)."""
        from evaluation_engine import EvaluationEngine
        from pipeline.production_steps import _apply_real_position_sizes

        df = _universe(var=(0.5, 0.5, 0.5))
        assert _apply_real_position_sizes(df, None) == []
        assert df["position_size"].isna().all()
        out = EvaluationEngine(max_portfolio_heat=0.06).evaluate_portfolio(df)
        assert math.isnan(out["Portfolio_Heat"].iloc[0])
        assert out["Action Signal"].tolist() == ["BUY", "STRONG BUY", "BUY"]

    def test_held_symbol_outside_universe_fails_closed(self):
        """A held position known to exist but absent from this cycle (no
        price/VaR): heat stays NaN (unmeasured) but the halt fails CLOSED
        (2026-11-19, operator decision) -- every BUY/STRONG BUY -> AVOID."""
        from evaluation_engine import EvaluationEngine
        from pipeline.production_steps import _apply_real_position_sizes

        df = _universe(var=(0.01, 0.01, 0.01))
        missing = _apply_real_position_sizes(df, {"GONE": 5.0, "LOW": 1.0})
        assert missing == ["GONE"]
        assert df["position_size"].isna().all()
        out = EvaluationEngine(max_portfolio_heat=0.06).evaluate_portfolio(
            df, account_equity=1_000_000.0, unmeasured_held_symbols=missing,
        )
        assert math.isnan(out["Portfolio_Heat"].iloc[0])
        assert (out["Action Signal"] == "AVOID (HEAT LIMIT)").all()

    def test_zero_qty_holding_outside_universe_is_not_missing(self):
        from pipeline.production_steps import _apply_real_position_sizes

        df = _universe()
        assert _apply_real_position_sizes(df, {"GONE": 0.0, "LOW": 100.0}) == []
        assert df["position_size"].tolist() == [0.0, 0.0, 5000.0]

    def test_evaluate_portfolio_without_position_size_column_is_nan_not_10k(self):
        from evaluation_engine import EvaluationEngine

        df = _universe()  # no position_size: before, $10k each -> 0.07 -> halt
        out = EvaluationEngine(max_portfolio_heat=0.06).evaluate_portfolio(df)
        assert math.isnan(out["Portfolio_Heat"].iloc[0])
        assert out["Action Signal"].tolist() == ["BUY", "STRONG BUY", "BUY"]

    def test_heat_ignores_unheld_stops_and_is_nan_for_an_unstopped_held_position(self):
        from evaluation_engine import EvaluationEngine

        ee = EvaluationEngine()
        df = pd.DataFrame({"position_size": [0.0, 1000.0], "stop_loss_pct": [np.nan, 0.02]})
        # 1000 x 0.02 / 1000 equity.
        assert ee.calculate_portfolio_heat(df, account_equity=1000.0) == pytest.approx(0.02)
        df = pd.DataFrame({"position_size": [1000.0, 1000.0], "stop_loss_pct": [np.nan, 0.02]})
        assert math.isnan(ee.calculate_portfolio_heat(df, account_equity=2000.0))  # old: 0.01 (understated)

    def test_paper_holdings_reads_only_main_pipeline_positions(self):
        from data.paper_account_store import PaperAccountStore, PaperPosition
        from db_config import session_scope
        from pipeline.production_steps import _paper_pipeline_holdings

        store = PaperAccountStore()  # per-test temp DB (root conftest isolation)
        assert _paper_pipeline_holdings() == {}
        with session_scope(store.Session) as s:
            s.add(PaperPosition(symbol="AAA", strategy_id="main_pipeline", qty=3.0, avg_entry_price=10.0))
            s.add(PaperPosition(symbol="BBB", strategy_id="manual", qty=5.0, avg_entry_price=10.0))
            s.add(PaperPosition(symbol="CCC", strategy_id="main_pipeline", qty=0.0, avg_entry_price=10.0))
        assert _paper_pipeline_holdings() == {"AAA": 3.0}

    def test_paper_account_equity_is_ledger_equity(self):
        from data.paper_account_store import PaperAccountStore, PaperPosition
        from db_config import session_scope
        from pipeline.production_steps import _paper_account_equity
        from settings import settings

        store = PaperAccountStore()  # per-test temp DB (root conftest isolation)
        start = float(settings.FMP_PAPER_STARTING_CASH)
        assert _paper_account_equity() == pytest.approx(start)
        with session_scope(store.Session) as s:
            # Marking is stubbed in tests (no quote) -> valued at cost: 3 x $10.
            s.add(PaperPosition(symbol="AAA", strategy_id="main_pipeline", qty=3.0, avg_entry_price=10.0))
        assert _paper_account_equity() == pytest.approx(start + 30.0)

    def test_paper_account_equity_unreadable_or_non_positive_is_none(self, monkeypatch):
        from pipeline import production_steps as ps
        from execution.broker_base import AccountSnapshot

        monkeypatch.setattr(
            "data.paper_account_store.PaperAccountStore.get_account",
            lambda self: AccountSnapshot(equity=0.0, cash=0.0, buying_power=0.0),
        )
        assert ps._paper_account_equity() is None
        monkeypatch.setattr(
            "data.paper_account_store.PaperAccountStore.__init__",
            lambda self, *a, **k: (_ for _ in ()).throw(RuntimeError("db down")),
        )
        assert ps._paper_account_equity() is None

    def test_paper_holdings_unreadable_is_none(self, monkeypatch):
        from pipeline import production_steps as ps

        monkeypatch.setattr(
            "data.paper_account_store.PaperAccountStore.__init__",
            lambda self, *a, **k: (_ for _ in ()).throw(RuntimeError("db down")),
        )
        assert ps._paper_pipeline_holdings() is None


# ---------------------------------------------------------------------------
# Paper cold-start probe refuses unmeasured vol
# ---------------------------------------------------------------------------

class TestProbeRefusesUnmeasuredVol:
    """The unmeasured-vol rule lives in ``main_orchestrator._probe_weight_for_row``
    (reason ``vol_unmeasured``), so it is recorded in ``probe_skips`` and every
    caller of ``_execute_broker_orders`` gets it; Kelly Target is untouched."""

    @staticmethod
    def _row(**over):
        row = {"Symbol": "AGNC", "Action Signal": "BUY", "Kelly Target": 0.0,
               "Regime_Multiplier": 1.0, "Meta_Label_Composite": 1.0,
               "DualMomentum_Signal": "disabled", "GARCH_Vol": 0.25}
        row.update(over)
        return row

    @pytest.mark.parametrize("vol", [np.nan, 0.0, -0.1, np.inf, None])
    def test_unmeasured_vol_gets_no_probe(self, vol):
        from main_orchestrator import _probe_weight_for_row

        assert _probe_weight_for_row(self._row(GARCH_Vol=vol), 0.01) == (0.0, "vol_unmeasured")

    def test_missing_vol_column_gets_no_probe(self):
        from main_orchestrator import _probe_weight_for_row

        row = self._row()
        del row["GARCH_Vol"]
        assert _probe_weight_for_row(row, 0.01) == (0.0, "vol_unmeasured")

    def test_measured_vol_keeps_the_probe(self):
        from main_orchestrator import _probe_weight_for_row

        assert _probe_weight_for_row(self._row(), 0.01) == (0.01, None)

    def test_broker_step_no_longer_rewrites_the_dashboard(self):
        from pipeline import production_steps
        from pipeline.context import RunContext
        from pipeline.production_steps import BrokerExecutionStep

        assert not hasattr(production_steps, "_withhold_probe_without_measured_vol")
        ctx = RunContext(
            force_account=False, started_at=datetime.now(), watchlist_file="watchlist.txt",
            fetch_account_snapshot_fn=lambda *a, **k: None,
            build_macro_dto_fn=lambda *a, **k: None, get_provider_fn=lambda *a, **k: None,
            fetch_bars_fn=lambda *a, **k: {}, build_context_extras_fn=lambda *a, **k: {},
            advisory_evaluate_fn=lambda *a, **k: None,
        )
        ctx.dashboard_df = pd.DataFrame([self._row(GARCH_Vol=np.nan)])
        ctx.macro_dto = None
        with mock.patch("settings.settings.ADVISORY_ONLY", False), \
             mock.patch("settings.settings.PAPER_TRADING", True), \
             mock.patch("main_orchestrator._execute_broker_orders", new_callable=mock.AsyncMock) as m_exec:
            asyncio.run(BrokerExecutionStep().run(ctx))
        sent = m_exec.call_args.args[0]
        assert sent["Kelly Target"].tolist() == [0.0]  # as the risk logic set it

    def test_execute_broker_orders_places_nothing_and_records_probe_skip(self, monkeypatch):
        import main_orchestrator
        from tests.test_execute_broker_orders import (
            MockBroker, _install_fmp_paper_stack, _make_ts_store,
        )

        broker = MockBroker(equity=100_000.0)
        _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
        monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_PROBE_WEIGHT", 0.01, raising=False)
        import data.paper_account_store as pas
        monkeypatch.setattr(pas.PaperAccountStore, "count_closed_trades", lambda self, sid: 0)
        df = pd.DataFrame([
            self._row(Symbol="NOVOL", Price=10.0, GARCH_Vol=np.nan),
            self._row(Symbol="VOL", Price=10.0),
        ])
        with mock.patch.object(main_orchestrator.telemetry, "info") as m_info:
            asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
        assert [o.symbol for o in broker.submitted] == ["VOL"]
        assert df["Kelly Target"].tolist() == [0.0, 0.0]
        skip_calls = [c for c in m_info.call_args_list if c.args and "Paper probe withheld" in c.args[0]]
        assert len(skip_calls) == 1 and skip_calls[0].args[1] == "vol_unmeasured=1"
