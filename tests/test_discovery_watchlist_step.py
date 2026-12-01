"""Tests for DiscoveryWatchlistStep and the inputs it gathers (pipeline/production_steps.py).

Everything runs on temp files; nothing touches the live watchlist or state.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import pilots.discovery_watchlist_sync as dws
from data.robinhood_portfolio import AccountSnapshot
from execution import paper_lab_ledger as lab
from execution import paper_sleeves_ledger as sleeves
from settings import settings


@pytest.fixture
def files(tmp_path):
    watchlist = tmp_path / "watchlist.txt"
    watchlist.write_text("# mine\nOLD\n", encoding="utf-8")
    return SimpleNamespace(watchlist=watchlist)


# ── The pipeline step ────────────────────────────────────────────────────────

def _rec(symbol, action, rsi=50.0, synthetic=False, components={"rsi": 1.0}):
    return SimpleNamespace(
        symbol=symbol, action=action, key_indicators={"rsi": rsi}, synthetic_inputs=synthetic,
        score_components=components,
    )


def test_readings_treat_no_data_as_unmeasured():
    from pipeline.production_steps import _advisory_readings

    assert _advisory_readings([
        _rec("aaa", "SELL"),
        _rec("BBB", "HOLD", rsi=float("nan")),
        _rec("CCC", "HOLD", synthetic=True),
        _rec("DDD", "HOLD", components=None),  # the strategy engine failed
        _rec("EEE", "HOLD", components={"rsi": 1.0, "coverage_floor": -1.0}),  # too few inputs
    ]) == {"AAA": "SELL", "BBB": None, "CCC": None, "DDD": None, "EEE": None}


@pytest.mark.parametrize("fails", [False, True])
def test_a_real_recommendation_is_measured_unless_the_strategy_engine_failed(fails):
    """The marker against the real ``engine.advisory.evaluate``."""
    from unittest.mock import MagicMock

    import numpy as np
    import pandas as pd

    from engine.advisory import evaluate
    from pipeline.production_steps import _advisory_readings

    close = pd.Series(100.0 + np.sin(np.arange(300) / 5.0) * 5.0,
                      index=pd.bdate_range("2025-01-01", periods=300))
    bars = pd.DataFrame({"Open": close, "High": close + 1, "Low": close - 1,
                         "Close": close, "Volume": 1_000_000.0})
    market = MagicMock()
    market.get_latest_quote.return_value = SimpleNamespace(
        price=float(close.iloc[-1]), is_stale=False, source="test",
        timestamp=datetime.now(timezone.utc), previous_close=float(close.iloc[-2]),
    )
    market.get_historical_bars.return_value = bars
    market.get_intraday_bars.return_value = bars
    market.get_fundamentals.return_value = {}
    forecasting = MagicMock()
    forecasting.generate_forecast.return_value = {}
    history = MagicMock()
    history.get_bars.return_value = bars
    strategy = None
    if fails:
        strategy = MagicMock()
        strategy.evaluate_security.side_effect = RuntimeError("strategy down")

    rec = evaluate(
        "AAA", None, market, None, strategy_engine=strategy, forecasting_engine=forecasting,
        historical_store=history, precomputed_garch=0.2, persist_forecast=False,
    )

    assert np.isfinite(rec.key_indicators["rsi"])
    assert _advisory_readings([rec]) == {"AAA": None if fails else rec.action}


def _snapshot(age_hours=0.0, positions=None):
    return AccountSnapshot(
        positions=positions or {}, buying_power=0.0, total_equity=0.0, total_dividends=0.0,
        fetched_at=datetime.now(timezone.utc) - timedelta(hours=age_hours),
    )


def _ctx(files, **extras):
    return SimpleNamespace(
        force_account=False,
        watchlist_file=str(files.watchlist),
        recommendations=[],
        snapshot=_snapshot(),
        context_extras={"advisory_overlay_ok": True, "robinhood_positions": {}, **extras},
    )


@pytest.mark.parametrize("case", ["disabled", "synthetic", "dry_run", "advisory_failed"])
def test_step_skips_without_calling_sync(files, monkeypatch, case):
    from pipeline.production_steps import DiscoveryWatchlistStep

    calls = []
    monkeypatch.setattr(dws, "sync", lambda **k: calls.append(k))
    ctx = _ctx(files)
    if case == "disabled":
        monkeypatch.setattr(settings, "DISCOVERY_AUTO_WATCH_ENABLED", False)
    elif case == "synthetic":
        ctx.context_extras["data_is_synthetic"] = True
    elif case == "dry_run":
        ctx.force_account = True
    else:
        ctx.context_extras["advisory_overlay_ok"] = False

    DiscoveryWatchlistStep().run(ctx)

    assert calls == []


def test_step_runs_sync_and_never_raises(files, monkeypatch):
    from pipeline.production_steps import DiscoveryWatchlistStep

    calls = []

    def fake(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("boom")

    monkeypatch.setattr(dws, "sync", fake)
    ctx = _ctx(files)
    ctx.recommendations = [_rec("AAA", "SELL")]

    DiscoveryWatchlistStep().run(ctx)

    assert calls[0]["readings"] == {"AAA": "SELL"}
    assert calls[0]["watchlist_path"] == files.watchlist


def test_protected_symbols_cover_every_holding_source(files, monkeypatch):
    import execution.agentic_holdings as agentic
    from data.paper_account_store import PaperAccountStore
    from pipeline.production_steps import _discovery_watch_protected

    monkeypatch.setattr(agentic, "read_held_symbols", lambda *_: {"AGT"})
    monkeypatch.setattr(PaperAccountStore, "all_open_position_symbols", lambda self: {"PPR"})
    ctx = _ctx(files, robinhood_positions={"RH": {}})

    assert {"RH", "AGT", "PPR"} <= _discovery_watch_protected(ctx)


def test_protected_is_unknown_without_a_snapshot_or_on_a_read_error(files, monkeypatch):
    from data.paper_account_store import PaperAccountStore
    from pipeline.production_steps import _discovery_watch_protected

    assert _discovery_watch_protected(_ctx(files, robinhood_positions=None)) is None

    def boom(self):
        raise RuntimeError("db locked")

    monkeypatch.setattr(PaperAccountStore, "all_open_position_symbols", boom)
    assert _discovery_watch_protected(_ctx(files)) is None


@pytest.fixture
def books(files, tmp_path, monkeypatch):
    """A readable main paper ledger, no other ledger created, no Agentic file."""
    from data import paper_account_store as pas

    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path / "out")
    monkeypatch.setattr(settings, "PAPER_LAB_LEDGER_ENABLED", True)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_ENABLED", True)
    pas.PaperAccountStore().release()
    lab_path, sleeves_path = tmp_path / "lab_case.db", tmp_path / "sleeves_case.db"
    monkeypatch.setattr(lab, "resolve_paper_lab_database_url", lambda: (f"sqlite:///{lab_path}", None))
    monkeypatch.setattr(sleeves, "resolve_paper_sleeves_database_url",
                        lambda: (f"sqlite:///{sleeves_path}", None))
    return SimpleNamespace(ctx=_ctx(files), lab=lab_path, sleeves=sleeves_path, out=tmp_path / "out")


def _protected(books):
    from pipeline.production_steps import _discovery_watch_protected

    return _discovery_watch_protected(books.ctx)


def test_protected_is_empty_when_every_book_is_readable_and_empty(books):
    assert _protected(books) == set()
    assert not books.lab.exists() and not books.sleeves.exists()


@pytest.mark.parametrize("age, known", [(95.0, True), (97.0, False), (None, False)])
def test_protected_needs_a_recent_account_snapshot(books, age, known):
    books.ctx.snapshot = None if age is None else _snapshot(age, positions={"RH": object()})

    assert _protected(books) == ({"RH"} if known else None)


def _agentic_file(books, age_hours=0.0, positions=None, text=None):
    path = books.out / "agentic" / "agentic_holdings.json"
    path.parent.mkdir(parents=True)
    fetched = datetime.now(timezone.utc) - timedelta(hours=age_hours)
    path.write_text(text if text is not None else json.dumps(
        {"fetched_at": fetched.isoformat(), "source": "risk", "positions": positions or {}},
    ), encoding="utf-8")


def test_protected_covers_an_unpriced_agentic_holding(books):
    _agentic_file(books, positions={"AGT": {"quantity": 2, "average_cost": None, "current_price": None}})

    assert _protected(books) == {"AGT"}


@pytest.mark.parametrize("kwargs", [{"age_hours": 97.0}, {"text": "{not json"}])
def test_protected_is_unknown_with_an_untrustworthy_agentic_file(books, kwargs):
    _agentic_file(books, **kwargs)

    assert _protected(books) is None


@pytest.mark.parametrize("module, name", [(lab, "lab"), (sleeves, "sleeves")])
def test_protected_is_unknown_when_a_ledger_cannot_be_resolved(books, monkeypatch, module, name):
    resolver = f"resolve_paper_{name}_database_url"
    monkeypatch.setattr(module, resolver, lambda: (None, "names the main database"))
    assert _protected(books) is None

    def boom():
        raise RuntimeError("no")

    monkeypatch.setattr(module, resolver, boom)
    assert _protected(books) is None


@pytest.mark.parametrize("module, name", [(lab, "LAB"), (sleeves, "SLEEVES")])
def test_protected_ignores_a_ledger_switched_off_on_purpose(books, monkeypatch, module, name):
    monkeypatch.setattr(settings, f"PAPER_{name}_LEDGER_ENABLED", False)

    assert _protected(books) == set()


@pytest.mark.parametrize("ledger", ["lab", "sleeves"])
@pytest.mark.parametrize("content", [b"this is not a database" * 100, b""])
def test_protected_is_unknown_when_a_ledger_file_cannot_be_queried(books, ledger, content):
    getattr(books, ledger).write_bytes(content)

    assert _protected(books) is None


@pytest.mark.parametrize("module", [lab, sleeves])
def test_protected_is_unknown_when_a_ledger_cannot_be_opened(books, monkeypatch, module):
    name = "lab" if module is lab else "sleeves"
    getattr(books, name).write_bytes(b"")
    monkeypatch.setattr(module, f"open_{name}_store", lambda **_: None)

    assert _protected(books) is None


def _rating_event(symbol):
    return {"symbol": symbol, "score": 10.0, "tier": "BAD", "is_held": False}


def test_excluded_reads_the_rating_history(monkeypatch):
    from pipeline.production_steps import _discovery_watch_excluded
    from rating.symbol_rating_store import SymbolRatingStore

    monkeypatch.setattr(settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", True)
    monkeypatch.setattr(settings, "SYMBOL_RATING_DROP_THRESHOLD_CYCLES", 1)
    SymbolRatingStore().record_ratings([_rating_event("bad")])

    assert _discovery_watch_excluded() == {"BAD"}


def test_excluded_is_unknown_when_the_history_cannot_be_read(monkeypatch):
    from pipeline.production_steps import _discovery_watch_excluded

    monkeypatch.setattr(settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", True)

    assert _discovery_watch_excluded() is None  # no rating database yet


def test_excluded_is_a_real_empty_set_with_auto_drop_off(monkeypatch):
    from pipeline.production_steps import _discovery_watch_excluded

    monkeypatch.setattr(settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", False)

    assert _discovery_watch_excluded() == set()


def test_step_passes_unknown_inputs_to_sync_as_none(files, monkeypatch):
    from pipeline.production_steps import DiscoveryWatchlistStep

    calls = []
    monkeypatch.setattr(dws, "sync", lambda **k: calls.append(k))
    monkeypatch.setattr(settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", True)

    DiscoveryWatchlistStep().run(_ctx(files, robinhood_positions=None))

    # Lazy callables since batch review 14 (br009); their value is still None.
    assert calls[0]["protected"]() is None and calls[0]["excluded"]() is None


def test_all_open_position_symbols_spans_strategies(tmp_path):
    from data.paper_account_store import PaperAccountStore, PaperPosition, session_scope

    store = PaperAccountStore(f"sqlite:///{tmp_path / 'paper.db'}")
    assert store.all_open_position_symbols() == set()
    with session_scope(store.Session) as session:
        for symbol, strategy, qty in (("AAA", "main_pipeline", 1), ("bbb", "module/x", 2), ("CCC", "manual", 0)):
            session.add(PaperPosition(symbol=symbol, strategy_id=strategy, qty=qty, avg_entry_price=1.0))

    assert store.all_open_position_symbols() == {"AAA", "BBB"}


def test_all_open_position_symbols_raises_on_a_ledger_without_the_table(tmp_path):
    from data.paper_account_store import PaperAccountStore

    path = tmp_path / "empty.db"
    path.write_bytes(b"")
    store = PaperAccountStore(f"sqlite:///{path}", readonly=True)

    with pytest.raises(Exception, match="paper_positions"):
        store.all_open_position_symbols()
