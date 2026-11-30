"""
tests/test_dual_momentum.py
===========================
Unit, edge-case, and lookahead-leakage tests for DualMomentumAllocator.

Scenarios covered
-----------------
1. US equity wins (SPY >> VEU > BIL)          -> allocate to SPY
2. International equity wins (VEU >> SPY > BIL) -> allocate to VEU
3. Absolute momentum is negative (BIL wins)    -> allocate to BIL (safe)
4. US equity ties safe (boundary condition)    -> allocate to BIL (safe)
5. Missing data for one risky asset            -> UNAVAILABLE (no partial decision)
6. Insufficient history                        -> UNAVAILABLE (empty), never BIL
7. Lookahead-leakage test: perturbing future data must NOT change current decision
9. Proxies absent from price_data are fetched through the provider;
   unavailable (no fabricated BIL) when the provider fails too; a missing
   safe-asset return is unavailable, never read as 0.0%; the pipeline overlay
   skips Kelly zeroing on unavailable.
"""

import math
from datetime import date
from typing import Dict

import numpy as np
import pandas as pd
import pytest

import allocators.dual_momentum as dm_mod
from allocators.dual_momentum import DualMomentumAllocator, DualMomentumDecision


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_prices(
    n_days: int,
    start_price: float,
    end_price: float,
    ticker: str,
    start_date: str = "2023-01-01",
) -> Dict[str, pd.DataFrame]:
    """Build a deterministic price series as a mock price_data dict entry."""
    prices = np.linspace(start_price, end_price, n_days)
    dates = pd.date_range(start=start_date, periods=n_days, freq="B")
    df = pd.DataFrame(
        {
            "Open": prices * 0.99,
            "High": prices * 1.01,
            "Low": prices * 0.98,
            "Close": prices,
            "Volume": [1_000_000] * n_days,
        },
        index=dates,
    )
    return {ticker: df}


def _build_price_data(
    n_days: int = 280,
    spy_start: float = 100.0,
    spy_end: float = 120.0,
    veu_start: float = 100.0,
    veu_end: float = 105.0,
    bil_start: float = 100.0,
    bil_end: float = 101.5,  # ~1.5% return over the period
    start_date: str = "2023-01-01",
) -> Dict[str, pd.DataFrame]:
    """Convenience builder for a full three-ticker price_data dict."""
    data: Dict[str, pd.DataFrame] = {}
    for ticker, s, e in [
        ("SPY", spy_start, spy_end),
        ("VEU", veu_start, veu_end),
        ("BIL", bil_start, bil_end),
    ]:
        data.update(_make_prices(n_days, s, e, ticker, start_date))
    return data


def _as_of(price_data: Dict[str, pd.DataFrame], offset: int = 0) -> date:
    """Return last date in the price data + offset days (as decision date)."""
    last_idx = max(df.index[-1] for df in price_data.values())
    return (last_idx + pd.Timedelta(days=1 + offset)).date()


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------

@pytest.fixture
def allocator() -> DualMomentumAllocator:
    return DualMomentumAllocator(min_history_days=252)


# ---------------------------------------------------------------------------
# 1. Happy Path – SPY wins
# ---------------------------------------------------------------------------

def test_spy_wins(allocator):
    """SPY has the highest 12M return and beats the safe asset -> SPY allocated."""
    data = _build_price_data(spy_end=130.0, veu_end=108.0, bil_end=102.0)
    as_of = _as_of(data)
    alloc = allocator.decide(as_of, price_data=data)
    assert alloc == {"SPY": 1.0}, f"Expected SPY, got {alloc}"


# ---------------------------------------------------------------------------
# 2. VEU wins (relative momentum)
# ---------------------------------------------------------------------------

def test_veu_wins(allocator):
    """VEU beats SPY in relative momentum and both beat BIL -> VEU allocated."""
    data = _build_price_data(spy_end=110.0, veu_end=130.0, bil_end=102.0)
    as_of = _as_of(data)
    alloc = allocator.decide(as_of, price_data=data)
    assert alloc == {"VEU": 1.0}, f"Expected VEU, got {alloc}"


# ---------------------------------------------------------------------------
# 3. Absolute momentum negative -> safe asset
# ---------------------------------------------------------------------------

def test_absolute_momentum_negative(allocator):
    """Both risky assets underperform the safe asset -> BIL allocated."""
    # SPY and VEU decline; BIL rises slightly
    data = _build_price_data(spy_end=85.0, veu_end=90.0, bil_end=104.0)
    as_of = _as_of(data)
    alloc = allocator.decide(as_of, price_data=data)
    assert alloc == {"BIL": 1.0}, f"Expected BIL, got {alloc}"


# ---------------------------------------------------------------------------
# 4. Boundary: best risky ties safe asset (<=) -> safe
# ---------------------------------------------------------------------------

def test_boundary_tie_goes_to_safe(allocator):
    """When risky return equals safe return, the allocator takes the safe asset."""
    # Construct equal returns: SPY +2%, VEU +0%, BIL +2%
    # Use 280 days so lookback window (252) is satisfiable
    n = 280
    dates = pd.date_range("2023-01-01", periods=n, freq="B")

    def _df(start, end):
        prices = np.linspace(start, end, n)
        return pd.DataFrame(
            {"Open": prices, "High": prices, "Low": prices,
             "Close": prices, "Volume": [1e6] * n},
            index=dates,
        )

    data = {
        "SPY": _df(100, 102),
        "VEU": _df(100, 100),
        "BIL": _df(100, 102),  # exactly tied with SPY
    }
    as_of = (dates[-1] + pd.Timedelta(days=1)).date()
    alloc = allocator.decide(as_of, price_data=data)
    # best_risky_ret == safe_ret -> condition is <= -> BIL
    assert alloc == {"BIL": 1.0}, f"Expected BIL on tie, got {alloc}"


# ---------------------------------------------------------------------------
# 5. Missing data for one risky asset -> graceful degradation
# ---------------------------------------------------------------------------

def test_missing_risky_asset(monkeypatch):
    """One risky asset with no data (absent from price_data AND its provider
    fetch fails) makes the decision UNAVAILABLE: a decision over the risky
    assets it has could still pick the safe asset and zero Kelly for both."""
    def _fail(ticker, start, end):
        raise RuntimeError(f"provider down for {ticker}")

    monkeypatch.setattr(dm_mod, "_provider_daily_bars", _fail)
    alloc_obj = DualMomentumAllocator(
        risky_assets=["SPY", "VEU"],
        safe_asset="BIL",
        min_history_days=252,
    )
    # Only provide SPY and BIL (no VEU)
    n = 280
    dates = pd.date_range("2023-01-01", periods=n, freq="B")

    def _df(s, e):
        prices = np.linspace(s, e, n)
        return pd.DataFrame(
            {"Open": prices, "High": prices, "Low": prices,
             "Close": prices, "Volume": [1e6] * n},
            index=dates,
        )

    data = {"SPY": _df(100, 130), "BIL": _df(100, 102)}
    as_of = (dates[-1] + pd.Timedelta(days=1)).date()
    assert alloc_obj.decide(as_of, price_data=data) == {}
    decision = alloc_obj.decide_detailed(as_of, price_data=data)
    assert decision.available is False
    assert decision.missing_tickers == ("VEU",)
    assert "risky asset(s) VEU" in decision.reason


def test_missing_risky_asset_with_negative_momentum_is_not_the_safe_asset(monkeypatch):
    """SPY falls, BIL rises, VEU has no data: comparing SPY alone would pick BIL
    (absolute momentum negative) and zero Kelly for SPY AND VEU on data that
    never looked at VEU. It must be unavailable."""
    monkeypatch.setattr(dm_mod, "_provider_daily_bars", _provider_from({}, []))
    data = {}
    data.update(_make_prices(300, 100.0, 85.0, "SPY"))
    data.update(_make_prices(300, 100.0, 104.0, "BIL"))

    decision = DualMomentumAllocator(min_history_days=252).decide_detailed(
        _as_of(data), price_data=data
    )
    assert decision.available is False
    assert decision.allocation == {}
    assert decision.missing_tickers == ("VEU",)


def test_missing_risky_asset_too_short_is_unavailable(monkeypatch):
    """VEU present in price_data but shorter than min_history_days."""
    monkeypatch.setattr(dm_mod, "_provider_daily_bars", _provider_from({}, []))
    data = {}
    data.update(_make_prices(300, 100.0, 130.0, "SPY"))
    data.update(_make_prices(100, 100.0, 105.0, "VEU"))
    data.update(_make_prices(300, 100.0, 101.0, "BIL"))
    decision = DualMomentumAllocator(min_history_days=252).decide_detailed(
        _as_of(data), price_data=data
    )
    assert decision.available is False
    assert decision.missing_tickers == ("VEU",)


def test_backtest_with_a_missing_risky_asset_makes_no_decisions(monkeypatch):
    """The walk-forward never trades on a decision that ignored a risky asset."""
    monkeypatch.setattr(dm_mod, "_provider_daily_bars", _provider_from({}, []))
    data = _build_price_data(n_days=400, spy_end=85.0, veu_end=90.0, bil_end=104.0)
    data.pop("VEU")
    result = DualMomentumAllocator(min_history_days=252).backtest(
        data["SPY"].index[0].date(), _as_of(data), price_data=data
    )
    assert result.empty


# ---------------------------------------------------------------------------
# 6. Insufficient history -> default to safe
# ---------------------------------------------------------------------------

def test_insufficient_history(allocator):
    """Too little history is UNAVAILABLE (empty allocation), not a fabricated
    safe-asset decision (it returned {"BIL": 1.0} before 2026-11)."""
    # Only 100 days – well below the 252 minimum
    data = _build_price_data(n_days=100, spy_end=130.0, veu_end=105.0, bil_end=102.0)
    as_of = _as_of(data)
    alloc = allocator.decide(as_of, price_data=data)
    assert alloc == {}, f"Expected unavailable (empty) on insufficient history, got {alloc}"
    decision = allocator.decide_detailed(as_of, price_data=data)
    assert decision.available is False
    assert set(decision.missing_tickers) == {"SPY", "VEU", "BIL"}


# ---------------------------------------------------------------------------
# 7. Lookahead-leakage test
# ---------------------------------------------------------------------------

def test_no_lookahead_leakage():
    """
    Perturbing prices AFTER the as_of_date must NOT change the allocation.

    Method: take a price history that produces a known allocation for a given
    as_of_date.  Then mutate all prices AFTER that date by 10x and re-run.
    The allocation must be identical, proving no future data leaked into the
    decision.
    """
    alloc_obj = DualMomentumAllocator(min_history_days=252)

    n = 280
    dates = pd.date_range("2023-01-01", periods=n, freq="B")
    as_of = (dates[260] + pd.Timedelta(days=1)).date()  # Decision date mid-series

    def _df(s, e):
        prices = np.linspace(s, e, n)
        return pd.DataFrame(
            {"Open": prices, "High": prices, "Low": prices,
             "Close": prices, "Volume": [1e6] * n},
            index=dates,
        )

    # Original data: SPY strong uptrend
    base_data = {
        "SPY": _df(100, 130),
        "VEU": _df(100, 106),
        "BIL": _df(100, 102),
    }
    alloc_base = alloc_obj.decide(as_of, price_data=base_data)

    # Perturbed data: multiply all prices AFTER as_of_date by 10 (extreme change)
    perturbed_data: Dict[str, pd.DataFrame] = {}
    for ticker, df in base_data.items():
        df_p = df.copy()
        future_mask = df_p.index > pd.Timestamp(as_of)
        df_p.loc[future_mask, "Close"] *= 10
        perturbed_data[ticker] = df_p

    alloc_perturbed = alloc_obj.decide(as_of, price_data=perturbed_data)

    assert alloc_base == alloc_perturbed, (
        f"Lookahead detected! Base={alloc_base}, Perturbed={alloc_perturbed}"
    )


# ---------------------------------------------------------------------------
# 8. Weights always sum to 1.0 and are non-negative
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("spy_end,veu_end,bil_end", [
    (130.0, 108.0, 102.0),   # SPY wins
    (110.0, 130.0, 102.0),   # VEU wins
    (85.0,  90.0,  104.0),   # BIL wins
])
def test_weights_sum_to_one(spy_end, veu_end, bil_end):
    """Allocation weights must always sum to 1.0 and be non-negative."""
    alloc_obj = DualMomentumAllocator(min_history_days=252)
    data = _build_price_data(spy_end=spy_end, veu_end=veu_end, bil_end=bil_end)
    as_of = _as_of(data)
    alloc = alloc_obj.decide(as_of, price_data=data)
    assert math.isclose(sum(alloc.values()), 1.0, abs_tol=1e-9)
    assert all(w >= 0.0 for w in alloc.values())


# ---------------------------------------------------------------------------
# 9. Proxy fetch and honest "unavailable" (2026-11 fix)
# ---------------------------------------------------------------------------

def _spy_only_pipeline_data(n: int = 300, spy_end: float = 130.0) -> Dict[str, pd.DataFrame]:
    """What the pipeline passes: ctx.tech_raw holds the universe + SPY only."""
    data = _make_prices(n, 100.0, spy_end, "SPY")
    data.update(_make_prices(n, 10.0, 11.0, "AAPL"))
    return data


def _provider_from(frames: Dict[str, pd.DataFrame], calls: list):
    def _fetch(ticker, start, end):
        calls.append(ticker)
        if ticker not in frames:
            raise RuntimeError(f"no data for {ticker}")
        return frames[ticker]
    return _fetch


def test_absent_proxies_are_fetched_through_the_provider(monkeypatch):
    data = _spy_only_pipeline_data(spy_end=130.0)
    extra = {}
    extra.update(_make_prices(300, 100.0, 105.0, "VEU"))
    extra.update(_make_prices(300, 100.0, 101.0, "BIL"))
    calls: list = []
    monkeypatch.setattr(dm_mod, "_provider_daily_bars", _provider_from(extra, calls))

    decision = DualMomentumAllocator(min_history_days=252).decide_detailed(
        _as_of(data), price_data=data
    )

    assert sorted(calls) == ["BIL", "VEU"]  # SPY came from price_data
    assert decision.available
    assert decision.allocation == {"SPY": 1.0}
    assert decision.reason == "relative_momentum_winner"
    assert decision.missing_tickers == ()


def test_unavailable_when_the_provider_also_fails(monkeypatch, caplog):
    data = _spy_only_pipeline_data()
    calls: list = []
    monkeypatch.setattr(dm_mod, "_provider_daily_bars", _provider_from({}, calls))
    allocator = DualMomentumAllocator(min_history_days=252)

    with caplog.at_level("WARNING", logger="allocators.dual_momentum"):
        decision = allocator.decide_detailed(_as_of(data), price_data=data)

    assert decision.available is False
    assert decision.allocation == {}
    assert "BIL" not in decision.allocation
    assert set(decision.missing_tickers) == {"BIL", "VEU"}
    assert "BIL" in decision.reason and "VEU" in decision.reason
    assert allocator.decide(_as_of(data), price_data=data) == {}
    assert "defaulting to safe asset" not in caplog.text


def test_missing_safe_asset_return_is_unavailable_not_zero(monkeypatch):
    """SPY and VEU both fall (negative 12M return). With BIL's return read as
    0.0% the old rule picked BIL; with no BIL data that is a fabricated
    decision. It must be unavailable."""
    data = {}
    data.update(_make_prices(300, 100.0, 85.0, "SPY"))
    data.update(_make_prices(300, 100.0, 90.0, "VEU"))
    monkeypatch.setattr(dm_mod, "_provider_daily_bars", _provider_from({}, []))

    decision = DualMomentumAllocator(min_history_days=252).decide_detailed(
        _as_of(data), price_data=data
    )
    assert decision.available is False
    assert decision.missing_tickers == ("BIL",)
    assert "safe asset BIL" in decision.reason


def test_safe_asset_present_but_too_short_is_unavailable(monkeypatch):
    data = {}
    data.update(_make_prices(300, 100.0, 130.0, "SPY"))
    data.update(_make_prices(300, 100.0, 105.0, "VEU"))
    data.update(_make_prices(120, 100.0, 101.0, "BIL"))  # present, too short
    monkeypatch.setattr(dm_mod, "_provider_daily_bars", _provider_from({}, []))

    decision = DualMomentumAllocator(min_history_days=252).decide_detailed(
        _as_of(data), price_data=data
    )
    assert decision.available is False
    assert decision.missing_tickers == ("BIL",)


def test_negative_absolute_momentum_still_yields_the_safe_asset(monkeypatch):
    """The legitimate safe-asset outcome is unchanged and marked available."""
    data = _build_price_data(spy_end=85.0, veu_end=90.0, bil_end=104.0)
    monkeypatch.setattr(dm_mod, "_provider_daily_bars", _provider_from({}, []))
    decision = DualMomentumAllocator(min_history_days=252).decide_detailed(
        _as_of(data), price_data=data
    )
    assert decision == DualMomentumDecision(
        {"BIL": 1.0}, True, "absolute_momentum_negative", ()
    )


def test_rule_never_reads_a_missing_safe_return_as_zero():
    with pytest.raises(KeyError):
        DualMomentumAllocator()._apply_dual_momentum_rule({"SPY": 0.10, "VEU": 0.05})


def test_backtest_holds_no_position_before_the_first_real_decision():
    """Months the allocator can't decide are not months in BIL: no record
    until the first available decision."""
    data = _build_price_data(n_days=400, spy_end=140.0, veu_end=110.0, bil_end=103.0)
    start = data["SPY"].index[0].date()
    end = _as_of(data)
    result = DualMomentumAllocator(min_history_days=252).backtest(start, end, price_data=data)
    assert not result.empty
    assert not result["allocation"].str.contains("BIL").any()
    assert result["return"].notna().all()


# ---------------------------------------------------------------------------
# 10. Pipeline overlay consumer (pipeline/production_steps.py)
# ---------------------------------------------------------------------------

def _overlay_dashboard() -> pd.DataFrame:
    return pd.DataFrame({
        "Symbol": ["SPY", "VEU", "AAPL"],
        "Kelly Target": [0.05, 0.04, 0.03],
    })


def _run_overlay_snippet(decision: DualMomentumDecision, monkeypatch) -> tuple:
    """Run the real overlay block of StrategyEvalStep against a stubbed
    allocator. The block is extracted from the module source so the test
    exercises the production code, not a copy."""
    import ast
    import inspect
    import textwrap
    from types import SimpleNamespace

    import pipeline.production_steps as ps

    src = inspect.getsource(ps)
    start = src.index("        # Dual Momentum Overlay\n")
    end = src.index("        # PORTFOLIO-LEVEL GROSS EXPOSURE CAP")
    block = textwrap.dedent(src[start:end])
    ast.parse(block)  # still valid Python on its own

    class _Alloc:
        def __init__(self, *a, **k):
            pass

        def decide_detailed(self, **kwargs):
            return decision

    settings = SimpleNamespace(
        USE_DUAL_MOMENTUM_OVERLAY=True,
        DUAL_MOMENTUM_RISKY_ASSETS=["SPY", "VEU"],
        DUAL_MOMENTUM_SAFE_ASSET="BIL",
    )
    ctx = SimpleNamespace(dashboard_df=_overlay_dashboard(), tech_raw={}, context_extras={})
    messages: list = []
    telemetry = SimpleNamespace(info=messages.append, warning=messages.append)
    from datetime import datetime, timezone

    ns = {
        "settings": settings, "ctx": ctx, "telemetry": telemetry,
        "DualMomentumAllocator": _Alloc, "datetime": datetime, "timezone": timezone,
    }
    exec(compile(block, "<overlay>", "exec"), ns)  # noqa: S102 - test-only, module source
    return ctx, messages


def test_overlay_unavailable_skips_kelly_zeroing(monkeypatch):
    decision = DualMomentumDecision({}, False, "no 12-month return for the safe asset BIL", ("BIL", "VEU"))
    ctx, messages = _run_overlay_snippet(decision, monkeypatch)
    assert ctx.dashboard_df["Kelly Target"].tolist() == [0.05, 0.04, 0.03]
    assert set(ctx.dashboard_df["DualMomentum_Signal"]) == {"unavailable"}
    assert ctx.context_extras["dual_momentum_unavailable"]["missing_tickers"] == ["BIL", "VEU"]
    assert any("unavailable" in str(m) for m in messages)


def test_overlay_real_safe_asset_decision_still_zeroes_risky_kelly(monkeypatch):
    decision = DualMomentumDecision({"BIL": 1.0}, True, "absolute_momentum_negative", ())
    ctx, _ = _run_overlay_snippet(decision, monkeypatch)
    assert ctx.dashboard_df["Kelly Target"].tolist() == [0.0, 0.0, 0.03]
    assert set(ctx.dashboard_df["DualMomentum_Signal"]) == {"BIL"}
    assert "dual_momentum_unavailable" not in ctx.context_extras


def test_probe_does_not_treat_unavailable_as_the_safe_asset(monkeypatch):
    """main_orchestrator's cold-start probe withholds risky assets only on the
    real safe-asset signal, not on "unavailable"."""
    import main_orchestrator

    monkeypatch.setattr(main_orchestrator.settings, "DUAL_MOMENTUM_SAFE_ASSET", "BIL", raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "DUAL_MOMENTUM_RISKY_ASSETS", ["SPY", "VEU"], raising=False)
    fn = main_orchestrator._probe_weight_for_row
    base = {"Symbol": "SPY", "Regime_Multiplier": 1.0, "Meta_Label_Composite": 1.0, "GARCH_Vol": 0.2}
    _w, reason_safe = fn({**base, "DualMomentum_Signal": "BIL"}, 0.01)
    _w2, reason_unavail = fn({**base, "DualMomentum_Signal": "unavailable"}, 0.01)
    assert reason_safe == "dual_momentum_safe_asset"
    assert reason_unavail is None



def test_backtest_cumulative_return_does_not_compound_an_unmeasured_month_as_zero(monkeypatch):
    """Audit f0170: a NaN monthly return used to be skipped by cumprod (the
    month compounded as 0%) so later months looked measured."""
    data = _build_price_data(n_days=400, spy_end=140.0, veu_end=110.0, bil_end=103.0)
    start = data["SPY"].index[0].date()
    end = _as_of(data)
    allocator = DualMomentumAllocator(min_history_days=252)
    real = DualMomentumAllocator._portfolio_return
    calls = {"n": 0}

    def gap_on_second(alloc, close_series, from_date, to_date):
        calls["n"] += 1
        return float("nan") if calls["n"] == 2 else real(alloc, close_series, from_date, to_date)

    monkeypatch.setattr(DualMomentumAllocator, "_portfolio_return", staticmethod(gap_on_second))
    result = allocator.backtest(start, end, price_data=data)
    assert len(result) >= 3
    assert result["return"].isna().sum() == 1
    first_gap = result["return"].isna().to_numpy().argmax()
    # From the unmeasured month on, the cumulative wealth is unknown, not a
    # number that silently treats the gap as flat.
    assert result["cumulative_return"].iloc[first_gap:].isna().all()
    assert result["cumulative_return"].iloc[:first_gap].notna().all()
