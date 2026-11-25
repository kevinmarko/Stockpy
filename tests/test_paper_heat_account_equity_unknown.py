"""Regression tests for the "Portfolio heat unmeasured (NaN; account equity
unknown)" warning flood (backlog A1, docs/known_issues/
paper_heat_account_equity_unknown_2026_11.md).

* The retrospective composer evaluates ONE closed trade's excursion through
  ``EvaluationEngine.evaluate_portfolio``. That frame is not a book, so it has
  no account equity; before the fix every composed trade logged the cycle-level
  heat warning (up to ``limit=100`` per Pilots API request), which read in the
  daemon log as "the paper heat limit never applies".
* The daemon cycle's ``_paper_account_equity()`` returns the real ledger
  equity for a daemon-shaped book (cash, several strategies, a short, names
  with no live quote marked at cost); it stays None only when the equity is
  truly unknown, and that branch now says why in the log.
"""
from __future__ import annotations

import logging

import pandas as pd
import pytest

_HEAT_WARNING = "account equity unknown"


def _heat_messages(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "portfolio heat" in r.getMessage().lower()]


def test_retrospective_excursion_does_not_log_cycle_heat_warning(caplog):
    """Fails before the fix: the single-trade frame logged the heat warning."""
    from evaluation_engine import EvaluationEngine
    from pilots.retrospective_composer import RetrospectiveComposer

    composer = RetrospectiveComposer.__new__(RetrospectiveComposer)
    composer.evaluation_engine = EvaluationEngine()
    composer.historical_store = None
    trade = {
        "trade_id": 1, "symbol": "AAPL", "side": "buy", "qty": 10,
        "entry_price": 100.0, "exit_price": 110.0,
        "entry_ts": "2026-11-01T15:00:00+00:00", "exit_ts": "2026-11-05T15:00:00+00:00",
        "strategy_id": "main_pipeline",
    }
    caplog.set_level(logging.INFO)
    composer._evaluate_trade_excursion(trade)
    assert not [m for m in _heat_messages(caplog) if _HEAT_WARNING in m]


def test_evaluate_portfolio_heat_opt_out_reports_nan_and_never_halts(caplog):
    from evaluation_engine import EvaluationEngine

    df = pd.DataFrame({
        "Symbol": ["AAA"], "Price": [10.0], "position_size": [1_000_000.0],
        "VaR 95": [-0.5], "Action Signal": ["BUY"],
    })
    caplog.set_level(logging.INFO)
    out = EvaluationEngine().evaluate_portfolio(
        df, data_provider={}, account_equity=1_000.0, assess_portfolio_heat=False,
    )
    assert pd.isna(out["Portfolio_Heat"].iloc[0])  # not measured, never 0.0
    assert out["Action Signal"].iloc[0] == "BUY"
    assert not _heat_messages(caplog)


def test_evaluate_portfolio_heat_default_still_halts_on_breach():
    """The default (the daemon cycle's call) keeps the heat-limit halt."""
    from evaluation_engine import EvaluationEngine

    df = pd.DataFrame({
        "Symbol": ["AAA"], "Price": [10.0], "position_size": [1_000_000.0],
        "VaR 95": [-0.5], "Action Signal": ["BUY"],
    })
    out = EvaluationEngine().evaluate_portfolio(df, data_provider={}, account_equity=1_000.0)
    assert out["Action Signal"].iloc[0] == "AVOID (HEAT LIMIT)"


def test_daemon_shaped_paper_book_yields_real_equity_and_measured_heat(monkeypatch, caplog):
    """Characterization: a daemon-like ledger produces its real equity and the
    cycle measures heat (no "equity unknown" warning)."""
    import data.paper_account_store as pas
    from data.paper_account_store import PaperAccountStore
    from evaluation_engine import EvaluationEngine
    from pipeline import production_steps as ps
    from settings import settings

    store = PaperAccountStore()  # per-test temp DB (root conftest isolation)
    fills = [
        ("c1", "AAPL", "buy", 10, 150.0, "main_pipeline"),
        ("c2", "MSFT", "buy", 5, 300.0, "main_pipeline"),
        ("c3", "SPY", "buy", 20, 500.0, "spy_timing/v1"),
        ("c4", "NVDA", "buy", 3, 100.0, "module/momentum"),
    ]
    for cid, sym, side, qty, px, sid in fills:
        assert store.apply_fill(cid, sym, side, qty, px, strategy_id=sid)
    assert store.apply_fill(
        "c5", "TSLA", "sell", 2, 200.0, strategy_id="module/random_control",
        allow_short=True, collateral_required=400.0,
    )
    # AAPL/SPY have live quotes; MSFT/NVDA/TSLA have none -> marked at cost.
    monkeypatch.setattr(pas, "_fetch_stock_prices", lambda syms: {"AAPL": 160.0, "SPY": 510.0})

    start = float(settings.FMP_PAPER_STARTING_CASH)
    cash = start - 1500.0 - 1500.0 - 10000.0 - 300.0 + 400.0
    expected = cash + 10 * 160.0 + 5 * 300.0 + 20 * 510.0 + 3 * 100.0 - 2 * 200.0
    equity = ps._paper_account_equity()
    assert equity == pytest.approx(expected)

    df = pd.DataFrame({
        "Symbol": ["AAPL", "MSFT", "GOOG"], "Price": [160.0, 310.0, 100.0],
        "VaR 95": [-0.02, -0.03, -0.025], "Action Signal": ["BUY", "HOLD", "BUY"],
    })
    missing = ps._apply_real_position_sizes(df, ps._paper_pipeline_holdings())
    caplog.set_level(logging.INFO)
    out = EvaluationEngine().evaluate_portfolio(
        df, data_provider={}, account_equity=equity, unmeasured_held_symbols=missing,
    )
    heat = float(out["Portfolio_Heat"].iloc[0])
    assert heat == pytest.approx(round((1600.0 * 0.02 + 1550.0 * 0.03) / expected, 4))
    assert not [m for m in _heat_messages(caplog) if _HEAT_WARNING in m]


@pytest.mark.parametrize("bad_equity", [0.0, -50.0, float("nan"), float("inf")])
def test_paper_account_equity_unknown_stays_none_and_says_why(monkeypatch, caplog, bad_equity):
    """CONSTRAINT #4: a truly unknown equity stays None. Fails before the fix
    on the log assertion: the non-finite / non-positive branch was silent, so
    the daemon log could not tell it apart from the retrospective noise."""
    from execution.broker_base import AccountSnapshot
    from pipeline import production_steps as ps

    monkeypatch.setattr(
        "data.paper_account_store.PaperAccountStore.get_account",
        lambda self: AccountSnapshot(equity=bad_equity, cash=0.0, buying_power=0.0),
    )
    caplog.set_level(logging.INFO)
    assert ps._paper_account_equity() is None
    msgs = [r.getMessage() for r in caplog.records]
    assert any("Paper account equity" in m and "heat unmeasured" in m for m in msgs), msgs
