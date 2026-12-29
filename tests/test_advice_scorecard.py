"""shared/advice_scorecard.py and its payload: right means right, luck stays labelled as luck."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from data.advice_call_store import SCORE_COLUMNS, AdviceCallStore
from execution.entry_decision_stats import nyse_sessions
from pilots import advice_scorecard as view
from shared.advice_scorecard import (
    HOLD_MARGIN,
    MIN_CALLS,
    MIN_PERIODS,
    build_scorecard,
    clustered_interval,
    track_records,
)

SESSIONS = nyse_sessions("2027-01-04", "2028-12-29")


def _call(day, symbol, action, stock, spy=0.0, held=False, status="filled"):
    row = dict.fromkeys(SCORE_COLUMNS)
    row.update(id=0, session_date=str(pd.Timestamp(day).date()), symbol=symbol, action=action, is_held=held,
               fill_status=status)
    for h in (5, 20, 60):
        row[f"fwd_ret_{h}d"], row[f"spy_ret_{h}d"] = stock, spy
    return row


def _card(*calls):
    return build_scorecard(pd.DataFrame(calls, columns=SCORE_COLUMNS))


def _score(card, action, h=20):
    return card["actions"][action]["by_horizon"][str(h)]


@pytest.mark.parametrize("action, stock, spy, held, right", [
    ("BUY", 0.03, 0.02, False, 1),
    ("BUY", 0.03, 0.04, False, 0),    # it rose, but SPY rose more
    ("BUY", -0.01, -0.05, False, 1),  # it fell, but less than SPY
    ("SELL", 0.01, 0.02, True, 1),
    ("SELL", 0.03, 0.02, True, 0),
    ("HOLD", -0.03, 0.0, True, 1),    # owned, trailed by less than the 4% margin
    ("HOLD", -0.05, 0.0, True, 0),
    ("HOLD", 0.50, 0.0, True, 1),     # owned and it soared: holding was right
    ("HOLD", 0.03, 0.0, False, 1),
    ("HOLD", 0.05, 0.0, False, 0),    # not owned and it beat SPY by more: missed
])
def test_what_counts_as_right(action, stock, spy, held, right):
    score = _score(_card(_call(SESSIONS[0], "AAA", action, stock, spy, held)), action)
    assert (score["calls_scored"], score["right"]) == (1, right)


def test_the_hold_margin_grows_with_the_horizon():
    card = _card(_call(SESSIONS[0], "AAA", "HOLD", 0.05, 0.0, False))
    assert [_score(card, "HOLD", h)["right"] for h in (5, 20, 60)] == [0, 0, 1]
    assert HOLD_MARGIN[5] < HOLD_MARGIN[20] < HOLD_MARGIN[60]


def test_against_doing_nothing_is_a_separate_question():
    card = _card(_call(SESSIONS[0], "AAA", "BUY", 0.03, 0.04), _call(SESSIONS[0], "BBB", "SELL", 0.01, 0.02))
    assert _score(card, "BUY")["right"] == 0 and _score(card, "BUY")["right_vs_nothing"] == 1
    assert _score(card, "SELL")["right"] == 1 and _score(card, "SELL")["right_vs_nothing"] == 0
    assert _score(card, "HOLD")["right_vs_nothing"] is None


def test_hold_with_unknown_holding_is_counted_but_not_judged():
    card = _card(_call(SESSIONS[0], "AAA", "HOLD", 0.0, 0.0, None))
    assert card["actions"]["HOLD"]["holding_unknown"] == 1
    assert _score(card, "HOLD")["calls_scored"] == 0 and _score(card, "HOLD")["hit_rate"] is None


def test_undue_outcomes_are_waiting_not_wrong():
    row = _call(SESSIONS[0], "AAA", "BUY", None, None, status="pending")
    card = _card(row)
    score = _score(card, "BUY")
    assert card["waiting"] == 1 and score["calls_logged"] == 1
    assert (score["calls_scored"], score["hit_rate"], score["avg_vs_spy"]) == (0, None, None)
    assert "No BUY call has been scored yet" in track_records(card)["BUY"]


def test_one_side_missing_is_not_scored():
    row = _call(SESSIONS[0], "AAA", "BUY", 0.05, None, status="no_bars")
    card = _card(row)
    assert _score(card, "BUY")["calls_scored"] == 0 and card["unmeasurable"] == 1


def test_repeat_calls_count_once_per_window():
    calls = [_call(d, "AAA", "BUY", 0.05) for d in SESSIONS[:40]]
    card = _card(*calls)
    assert [_score(card, "BUY", h)["calls_scored"] for h in (5, 20, 60)] == [8, 2, 1]
    assert _score(card, "BUY")["calls_measured"] == 40


def _many(edge, sessions, symbols=8, seed=0, action="BUY"):
    rng = np.random.default_rng(seed)
    return [_call(d, f"S{s}", action, float(rng.normal(edge, 0.03))) for d in sessions for s in range(symbols)]


def test_a_perfect_record_is_still_not_enough_data_when_small():
    few_calls = _card(*[_call(d, "AAA", "BUY", 0.5) for d in SESSIONS[:200]])           # 10 periods, 10 calls
    few_periods = _card(*[_call(SESSIONS[0], f"S{i}", "BUY", 0.5) for i in range(200)])  # 200 calls, 1 period
    for card in (few_calls, few_periods):
        score = _score(card, "BUY")
        assert score["hit_rate"] == 1.0 and score["verdict"] == "not_enough_data"
        assert score["hit_ci"] is None and score["edge_ci"] is None
        assert "too few to judge" in track_records(card)["BUY"]


@pytest.mark.parametrize("edge, action, verdict", [
    (0.02, "BUY", "better"), (-0.02, "BUY", "worse"), (0.0, "BUY", "unclear"),
    (-0.02, "SELL", "better"), (0.02, "SELL", "worse"),
])
def test_verdicts_with_enough_data(edge, action, verdict):
    score = _score(_card(*_many(edge, SESSIONS[:300], action=action)), action)
    assert score["calls_scored"] >= MIN_CALLS and score["periods"] >= MIN_PERIODS
    assert score["verdict"] == verdict
    low, high = score["edge_ci"]
    assert low < score["edge"] < high
    assert 0.0 <= score["hit_ci"][0] <= score["hit_rate"] <= score["hit_ci"][1] <= 1.0


def test_pure_luck_is_rarely_called_an_edge():
    """300 made-up logs with no edge, where each period's calls share one market
    shock: "better" plus "worse" should stay near the nominal 5%."""
    called = 0
    for seed in range(300):
        rng = np.random.default_rng(seed)
        shocks = rng.normal(0, 0.02, 15)
        calls = [_call(SESSIONS[20 * p], f"S{s}", "BUY", float(shocks[p] + rng.normal(0, 0.03)))
                 for p in range(15) for s in range(6)]
        called += _score(_card(*calls), "BUY")["verdict"] in ("better", "worse")
    assert called / 300 < 0.09


def test_treating_calls_in_one_period_as_separate_would_understate_the_range():
    values = np.repeat([0.05, -0.04, 0.03, -0.02, 0.01, 0.0], 20)
    _, clustered = clustered_interval(values, np.repeat(np.arange(6), 20))
    _, separate = clustered_interval(values, np.arange(120) * 2)
    assert clustered[1] - clustered[0] > 3 * (separate[1] - separate[0])


def test_baseline_is_the_same_test_on_every_stock_logged_that_day():
    calls = [_call(SESSIONS[0], "AAA", "BUY", 0.05)]
    calls += [_call(SESSIONS[0], f"H{i}", "HOLD", 0.05 if i < 2 else -0.05) for i in range(3)]
    calls += [_call(SESSIONS[1], "ZZZ", "HOLD", 0.9)]  # another day: not in the comparison
    assert _score(_card(*calls), "BUY")["baseline_rate"] == pytest.approx(0.75)


def test_payload_is_plain_json():
    card = _card(*_many(0.01, SESSIONS[:260]), _call(SESSIONS[0], "HHH", "HOLD", 0.0, held=None))
    json.dumps(card, allow_nan=False)
    json.dumps(_card(), allow_nan=False)


# ── Payload and tools ────────────────────────────────────────────────────────

AT = datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc)


def test_view_before_the_first_logged_call():
    AdviceCallStore()  # creates the empty tables
    card = view.advice_scorecard_view()
    assert (card["calls_logged"], card["reason"]) == (0, view.REASON_EMPTY)


def test_view_when_the_database_has_no_table_yet(tmp_path, monkeypatch):
    import sqlite3

    import data.advice_call_store as acs

    db = tmp_path / "live.db"
    sqlite3.connect(db).close()
    monkeypatch.setattr(acs, "resolve_database_url", lambda: f"sqlite:///{db}")
    assert view.advice_scorecard_view()["reason"] == view.REASON_EMPTY


def test_view_with_calls_and_no_results_yet():
    AdviceCallStore().record_calls([{"symbol": "AAA", "action": "BUY"}], session_date=AT.date(), decided_at=AT)
    card = view.advice_scorecard_view()
    assert (card["calls_logged"], card["waiting"], card["reason"]) == (1, 1, view.REASON_NONE_SCORED)
    assert view.track_record_line("BUY").startswith("No BUY call has been scored yet")
    assert view.track_record_line("RISK REDUCE") is None


def test_unreadable_is_never_shown_as_empty(monkeypatch):
    monkeypatch.setattr(view, "_compute", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    card = view.advice_scorecard_view()
    assert card["calls_logged"] is None and card["actions"] is None and card["reason"] == view.REASON_UNREADABLE
    assert view.track_record_line("BUY") is None


def test_view_scores_filled_calls_end_to_end():
    store = AdviceCallStore()
    store.record_calls([{"symbol": "AAA", "action": "BUY"}], session_date=AT.date(), decided_at=AT)
    store.apply_fills([{"id": 1, "fill_status": "pending", "fwd_ret_5d": 0.04, "spy_ret_5d": 0.01}], filled_at=AT)
    card = view.advice_scorecard_view()
    score = card["actions"]["BUY"]["by_horizon"]["5"]
    assert (score["right"], score["calls_scored"], score["avg_vs_spy"]) == (1, 1, 0.03)
    assert card["reason"] is None
    assert "right 1 of 1 times over 5 days" in view.track_record_line("BUY")


def test_endpoint(monkeypatch):
    from fastapi.testclient import TestClient

    from api import pilots_api

    monkeypatch.setattr(pilots_api.advice_scorecard, "advice_scorecard_view", lambda: {"calls_logged": 0})
    pilots_api.app.dependency_overrides[pilots_api.require_read_token] = lambda: None
    try:
        response = TestClient(pilots_api.app).get("/calibration/advice-scorecard")
    finally:
        pilots_api.app.dependency_overrides.pop(pilots_api.require_read_token, None)
    assert response.status_code == 200 and response.json() == {"calls_logged": 0}


def test_mcp_recommendation_leads_with_the_headline_and_the_record(monkeypatch):
    from types import SimpleNamespace

    import investyo_mcp_server as srv

    monkeypatch.setattr(view, "advice_scorecard_view", lambda: {"actions": {"BUY": {"summary": "Right 1 of 1."}}})
    lines = srv._advice_lines(SimpleNamespace(action="BUY", headline="Watch only: not proven", evidence_note="Because."))
    assert lines == ["- **Headline**: Watch only: not proven", "- **Evidence**: Because.",
                     "- **Track record**: Right 1 of 1."]
