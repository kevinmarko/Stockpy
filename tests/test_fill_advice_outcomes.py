"""scripts/fill_advice_outcomes.py: outcomes are measured exactly, once due, or not at all."""
from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import text

from data.advice_call_store import HORIZONS, AdviceCallStore
from execution.entry_decision_stats import forward_window_returns, nyse_sessions
from scripts import fill_advice_outcomes as fill
from scripts import fill_entry_decision_outcomes as daily_job

AT = datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc)
SESSIONS = nyse_sessions("2026-10-01", "2027-05-28")


def _closes(seed, sessions=SESSIONS):
    steps = np.random.default_rng(seed).normal(0.0005, 0.02, len(sessions))
    return pd.Series(100.0 * np.exp(np.cumsum(steps)), index=sessions)


class _Bars:
    """HistoricalStore stand-in: ``stored`` is on disk, ``vendor`` is what a top-up returns."""

    def __init__(self, stored, vendor=None):
        self.stored, self.vendor, self.asked = stored, vendor or {}, []

    def read_stored_bars(self, symbol, lookback_days=0):
        closes = self.stored.get(symbol)
        return pd.DataFrame() if closes is None else pd.DataFrame({"Close": closes})

    def get_bars_bulk(self, symbols, lookback_days=0):
        self.asked.append(list(symbols))
        return {s: pd.DataFrame({"Close": self.vendor[s]}) for s in symbols if s in self.vendor}


@pytest.fixture
def store(tmp_path):
    return AdviceCallStore(f"sqlite:///{tmp_path / 'advice.db'}")


def _log(store, day, *symbols, action="BUY"):
    store.record_calls([{"symbol": s, "action": action} for s in symbols],
                       session_date=pd.Timestamp(day).date(), decided_at=AT)


def _rows(store):
    with store.engine.connect() as conn:
        return {(r._mapping["symbol"], r._mapping["session_date"]): dict(r._mapping)
                for r in conn.execute(text("select * from advice_calls"))}


def _run(store, bars, today, **kw):
    return fill.run(store=store, hist=bars, fetch_hist=bars, today=today, **{"fetch": False, **kw})


def test_window_returns_equals_the_reference_implementation():
    closes = _closes(1).drop(SESSIONS[[12, 30, 77]])
    days = pd.DatetimeIndex([*SESSIONS[:110], pd.Timestamp("2026-10-03"), pd.Timestamp("2026-11-26")])
    today = SESSIONS[100]
    sessions = SESSIONS[SESSIONS <= today]
    got = fill.window_returns(closes, days, sessions, today)
    for i, day in enumerate(days):
        want = forward_window_returns(closes, day, HORIZONS, today=today, sessions=sessions)
        for h in HORIZONS:
            if want[h]["ret"] is None:
                assert np.isnan(got[h][i]), (day, h)
            else:
                assert got[h][i] == pytest.approx(want[h]["ret"], abs=1e-15), (day, h)


def test_fills_each_horizon_as_it_comes_due(store):
    aaa, spy = _closes(1), _closes(2)
    bars = _Bars({"AAA": aaa, "SPY": spy})
    _log(store, SESSIONS[40], "AAA")
    key = ("AAA", str(SESSIONS[40].date()))

    assert _run(store, bars, SESSIONS[45])["pending"] == 1  # the 5th session is today: not over yet
    assert _rows(store)[key]["fwd_ret_5d"] is None
    _run(store, bars, SESSIONS[46])
    row = _rows(store)[key]
    assert row["fwd_ret_5d"] == pytest.approx(aaa.iloc[45] / aaa.iloc[40] - 1)
    assert row["spy_ret_5d"] == pytest.approx(spy.iloc[45] / spy.iloc[40] - 1)
    assert row["fwd_ret_20d"] is None and row["fill_status"] == "pending"
    assert _run(store, bars, SESSIONS[101])["filled"] == 1
    assert _rows(store)[key]["fwd_ret_60d"] == pytest.approx(aaa.iloc[100] / aaa.iloc[40] - 1)


def test_no_lookahead_prices_after_today_change_nothing(tmp_path):
    today = SESSIONS[70]
    results = []
    for name, scale in (("a", 1.0), ("b", 50.0)):
        store = AdviceCallStore(f"sqlite:///{tmp_path / name}.db")
        for i in range(30, 70):
            _log(store, SESSIONS[i], "AAA")
        aaa, spy = _closes(1), _closes(2)
        aaa[aaa.index >= today] *= scale
        spy[spy.index >= today] *= scale
        _run(store, _Bars({"AAA": aaa, "SPY": spy}), today)
        results.append([(k, r["fwd_ret_5d"], r["spy_ret_20d"], r["fill_status"]) for k, r in _rows(store).items()])
    assert results[0] == results[1]


def test_a_gap_stays_empty_and_ends_as_no_bars_never_zero(store):
    aaa = _closes(1).drop(SESSIONS[45])  # the 5-day target is missing
    _log(store, SESSIONS[40], "AAA", "GONE")
    bars = _Bars({"AAA": aaa, "SPY": _closes(2)})
    _run(store, bars, SESSIONS[60])
    row = _rows(store)[("AAA", str(SESSIONS[40].date()))]
    assert row["fwd_ret_5d"] is None and row["spy_ret_5d"] is not None and row["fill_status"] == "pending"
    summary = _run(store, bars, SESSIONS[40 + 60 + 7])
    assert summary["no_bars"] == 2
    row = _rows(store)[("AAA", str(SESSIONS[40].date()))]
    assert row["fwd_ret_5d"] is None and row["fwd_ret_60d"] is not None and row["fill_status"] == "no_bars"


def test_a_closed_day_is_final(store):
    _log(store, "2026-11-26", "AAA")  # Thanksgiving
    summary = _run(store, _Bars({"AAA": _closes(1), "SPY": _closes(2)}), SESSIONS[60])
    assert summary["not_a_session"] == 1


def test_only_changed_rows_are_written(store):
    bars = _Bars({"AAA": _closes(1), "SPY": _closes(2)})
    _log(store, SESSIONS[40], "AAA")
    assert _run(store, bars, SESSIONS[46])["updated"] == 1
    assert _run(store, bars, SESSIONS[47])["updated"] == 0
    assert _run(store, bars, SESSIONS[61])["updated"] == 1


def test_names_that_left_the_universe_are_topped_up_within_the_limit(store):
    gone = [f"G{i}" for i in range(5)]
    vendor = {s: _closes(i) for i, s in enumerate(gone)}
    bars = _Bars({"SPY": _closes(9), "AAA": _closes(8)}, {**vendor, "SPY": _closes(9)})
    _log(store, SESSIONS[40], "AAA", *gone)
    summary = _run(store, bars, SESSIONS[46], fetch=True, max_top_up=3)
    assert bars.asked[0] == ["SPY"] and len(bars.asked[1]) == 3
    assert "AAA" not in bars.asked[1]
    assert (summary["topped_up"], summary["top_up_waiting"]) == (3, 2)
    filled = [k for k, r in _rows(store).items() if r["fwd_ret_5d"] is not None]
    assert len(filled) == 4


def test_unfetchable_names_do_not_block_the_rest(store):
    """The starting point moves each day, so every name gets its turn."""
    names = [f"D{i}" for i in range(9)]
    bars = _Bars({"SPY": _closes(9)})
    _log(store, SESSIONS[40], *names)
    for day in SESSIONS[46:60]:
        _run(store, bars, day, fetch=True, max_top_up=3)
    assert {s for ask in bars.asked for s in ask} >= set(names)


def test_dry_run_writes_and_fetches_nothing(store):
    bars = _Bars({"AAA": _closes(1), "SPY": _closes(2)})
    _log(store, SESSIONS[40], "AAA")
    summary = _run(store, bars, SESSIONS[46], dry_run=True, fetch=True)
    assert summary["to_write"] == 1 and summary["updated"] == 0 and bars.asked == []
    assert _rows(store)[("AAA", str(SESSIONS[40].date()))]["fwd_ret_5d"] is None


# ── The daily job that is already scheduled ──────────────────────────────────

def test_the_scheduled_job_fills_advice_too(monkeypatch, capsys):
    monkeypatch.setattr(daily_job, "run", lambda **k: {
        "pending_rows": 0, "filled": 0, "still_pending": 0, "no_bars": 0, "not_a_session": 0, "updated": 0,
        "errors": 0, "topped_up": [], "top_up_failed": [], "rows": []})
    monkeypatch.setattr(fill, "run", lambda **k: {"filled": 7, **k})
    assert daily_job.main(["--json"]) == 0
    assert '"filled": 7' in capsys.readouterr().out


def test_an_advice_failure_never_fails_the_scheduled_job(monkeypatch, capsys):
    monkeypatch.setattr(daily_job, "run", lambda **k: {
        "pending_rows": 0, "filled": 0, "still_pending": 0, "no_bars": 0, "not_a_session": 0, "updated": 0,
        "errors": 0, "topped_up": [], "top_up_failed": [], "rows": []})

    def boom(**k):
        raise RuntimeError("advice down")

    monkeypatch.setattr(fill, "run", boom)
    assert daily_job.main([]) == 0
    assert "advice down" in capsys.readouterr().out
