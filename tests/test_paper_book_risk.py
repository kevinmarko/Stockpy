"""Tests for pilots/paper_book_risk.py and GET /pilots/paper-broker/risk."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from pilots import paper_book_risk as pbr

NOW = datetime(2026, 12, 23, 21, 0, tzinfo=timezone.utc)
DAYS = pd.bdate_range(end="2026-12-22", periods=260)
RNG = np.random.default_rng(7)
SPY, IEF, SPREAD, A, B, C = (RNG.normal(0, s, len(DAYS)) for s in (0.01, 0.004, 0.003, 0.001, 0.001, 0.01))


def _prices(r):
    return pd.Series(100 * np.cumprod(1 + np.asarray(r)), index=DAYS)


@pytest.fixture()
def bars():
    return {"SPY": _prices(SPY), "IEF": _prices(IEF), "HYG": _prices(IEF + SPREAD),
            "AAA": _prices(1.5 * SPY + 0.5 * IEF + 2.0 * SPREAD + A),
            "BBB": _prices(1.5 * SPY + 0.5 * IEF + 2.0 * SPREAD + B),
            "CCC": _prices(C)}


class FakeStore:
    engine = None

    def __init__(self, positions, closed=()):
        self.positions, self.closed = positions, list(closed)

    def get_account_and_positions(self):
        snaps = [SimpleNamespace(symbol=s, strategy_id=sid, qty=mv / 100.0, avg_entry_price=100.0, market_value=mv,
                                 unrealized_pl=0.0, mark_is_estimated=mv is None) for s, sid, mv, _ in self.positions]
        return SimpleNamespace(equity=10_000.0, cash=1_000.0), snaps

    def open_position_entry_ts_by_strategy(self, ids):
        return {(sid, s): e for s, sid, _, e in self.positions}

    def get_full_closed_trades(self, limit=0):
        if isinstance(self.closed, Exception):
            raise self.closed
        return self.closed


def _run(bars, positions, closed=(), now=NOW, calls=None):
    def closes(sym, may_fetch):
        if calls is not None:
            calls.append((sym, may_fetch))
        return bars.get(sym, pd.Series(dtype=float))

    return pbr.compute_book_risk(store=FakeStore(positions, closed), now=now, closes=closes)


T1, T2, T3 = (NOW - timedelta(days=d) for d in (20, 19, 18))
BOOK = [("AAA", "main_pipeline", 1000.0, T1), ("BBB", "main_pipeline", 1000.0, T2),
        ("SPY", "module/momentum", 5000.0, T1)]


def test_the_joint_fit_recovers_the_sensitivities_it_was_built_with(bars):
    out = _run(bars, BOOK)
    got = {s["key"]: s for s in out["sensitivities"]}
    assert out["error"] is None and out["positions"] == 2           # the sleeve's SPY is not the book
    assert got["stocks"]["beta"] == pytest.approx(1.5, abs=0.05)
    assert got["rates"]["beta"] == pytest.approx(0.5, abs=0.1)
    assert got["credit"]["beta"] == pytest.approx(2.0, abs=0.1)
    assert all(s["clear"] for s in got.values())
    assert got["stocks"]["usd_per_1pct_fall"] == pytest.approx(-0.01 * got["stocks"]["beta"] * 2000.0)
    assert out["sessions"] == pbr.WINDOW and out["r_squared"] > 0.95


def test_two_names_that_move_as_one_are_one_bet_and_one_group(bars):
    out = _run(bars, BOOK)
    assert out["independent_bets"] == pytest.approx(1.0, abs=0.05)
    assert [g["symbols"] for g in out["groups"]] == [["AAA", "BBB"]]
    assert out["groups"][0]["share"] == pytest.approx(1.0)
    apart = _run(bars, [BOOK[0], ("CCC", "main_pipeline", 1500.0, T2)])
    assert apart["independent_bets"] > 1.6 and apart["groups"] == []


def test_missing_credit_bars_are_unavailable_never_zero(bars):
    del bars["HYG"]
    got = {s["key"]: s for s in _run(bars, BOOK)["sensitivities"]}
    assert got["credit"]["beta"] is None and got["credit"]["usd_per_1pct_fall"] is None
    assert "HYG" in got["credit"]["reason"] and got["stocks"]["beta"] is not None


def test_without_the_market_no_sensitivity_is_shown(bars):
    del bars["SPY"]
    rows = _run(bars, BOOK)["sensitivities"]
    assert all(r["beta"] is None and r["reason"] for r in rows)


def test_a_book_mostly_without_prices_says_so(bars):
    out = _run(bars, [BOOK[0], ("NOBARS", "main_pipeline", 5000.0, T2)])
    assert out["independent_bets"] is None and out["sensitivities"] == []
    assert "17%" in out["reason"]
    assert out["sectors"][0]["sector"] == pbr.UNKNOWN               # the shares still show


def test_an_empty_or_unpriced_book_is_a_reason_not_a_zero(bars):
    assert _run(bars, [])["reason"] == "no open main_pipeline position"
    out = _run(bars, [])
    assert out["gross_value"] is None and out["independent_bets"] is None


def test_only_the_bond_etfs_may_reach_a_vendor(bars):
    calls = []
    _run(bars, BOOK, calls=calls)
    assert {s for s, fetch in calls if fetch} == {"IEF", "HYG"}


def _closed(sym, entry, exit_, sid="main_pipeline"):
    return {"symbol": sym, "strategy_id": sid, "entry_ts": entry.isoformat(), "exit_ts": exit_.isoformat()}


def test_the_limit_counts_the_entry_that_followed_its_twin(bars):
    lim = _run(bars, BOOK)["correlation_limit"]
    assert (lim["entries"], lim["checked"], lim["would_block"]) == (2, 2, 1)
    assert lim["examples"][0]["symbol"] == "BBB" and lim["examples"][0]["held"] == "AAA"
    assert lim["active"] is False


def test_the_limit_uses_the_holdings_of_that_moment(bars):
    # AAA was sold before BBB was bought; a module sleeve's AAA never counts; two partial closes are one entry.
    closed = [_closed("AAA", T1, T1 + timedelta(hours=2)), _closed("AAA", T1, T1 + timedelta(hours=3)),
              _closed("AAA", T1, NOW, "module/x")]
    lim = _run(bars, [("BBB", "main_pipeline", 1000.0, T2)], closed)["correlation_limit"]
    assert (lim["entries"], lim["would_block"]) == (2, 0)
    still_held = [_closed("AAA", T1, T3)]
    assert _run(bars, [("BBB", "main_pipeline", 1000.0, T2)], still_held)["correlation_limit"]["would_block"] == 1


def test_an_entry_without_history_is_not_checked_rather_than_passed(bars):
    lim = _run(bars, [BOOK[0], ("NOBARS", "main_pipeline", 10.0, T2)])["correlation_limit"]
    assert (lim["entries"], lim["checked"]) == (2, 1)


def test_prices_after_an_entry_do_not_change_its_verdict(bars):
    before = _run(bars, BOOK)["correlation_limit"]
    for s in ("AAA", "BBB"):
        after = bars[s].index >= pd.Timestamp(T2.date())
        bars[s] = bars[s].where(~after, bars[s] * RNG.uniform(0.5, 1.5, len(bars[s])))
    assert _run(bars, BOOK)["correlation_limit"] == before


def test_todays_unfinished_bar_is_not_used(bars):
    before = _run(bars, BOOK)
    for s in bars:
        bars[s] = pd.concat([bars[s], pd.Series([1.0], index=[pd.Timestamp("2026-12-23")])])
    after = _run(bars, BOOK)
    assert after["sensitivities"] == before["sensitivities"]


def test_unreadable_closed_trades_and_store_never_raise(bars):
    store = FakeStore(BOOK)
    store.closed = RuntimeError("locked")
    out = pbr.compute_book_risk(store=store, now=NOW, closes=lambda s, f: bars.get(s))
    assert out["correlation_limit"]["would_block"] is None and out["sensitivities"]
    broken = pbr.compute_book_risk(store=SimpleNamespace(), now=NOW)
    assert broken["error"] and broken["gross_value"] is None


def test_endpoint_returns_the_shape_and_never_500s(monkeypatch):
    from api import pilots_api

    client = TestClient(pilots_api.app, client=("127.0.0.1", 54127))
    ok = client.get("/pilots/paper-broker/risk")
    assert ok.status_code == 200 and set(ok.json()) == set(pbr._empty(None, NOW))

    def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(pbr, "compute_book_risk", boom)
    bad = client.get("/pilots/paper-broker/risk")
    assert bad.status_code == 200 and "boom" in bad.json()["error"]
