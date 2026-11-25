"""Tests for sizing/kelly_pace.py (backlog F5: Kelly sample pace and projected fill date)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from sizing import kelly
from sizing import kelly_pace as kp

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


def _exits(n, *, days_ago_start=1, step_days=1.0):
    return [NOW - timedelta(days=days_ago_start + i * step_days) for i in range(n)]


# ---------------------------------------------------------------------------
# pure math
# ---------------------------------------------------------------------------
def test_projected_date_is_needed_over_pace():
    # 8 closes in the last 4 weeks -> 2/week; 20 in the sample, 10 needed -> 5 weeks.
    out = kp.pace_and_eta(_exits(8, step_days=3), 20, min_required=30,
                          since="2026-10-01", now=NOW, window_weeks=4)
    assert out["status"] == "projected"
    assert out["n_closed_in_window"] == 8
    assert out["observed_weeks"] == pytest.approx(4.0)
    assert out["trades_per_week"] == pytest.approx(2.0)
    assert out["trades_needed"] == 10
    assert out["projected_date"] == (NOW + timedelta(weeks=5)).date().isoformat()
    assert out["kelly_sample_start_date"] == "2026-10-01"
    json.dumps(out, allow_nan=False)


def test_window_is_clipped_to_the_sample_start():
    # Sample started 3 weeks ago: the pace divides by 3 weeks, not the 4-week window.
    since = NOW - timedelta(weeks=3)
    out = kp.pace_and_eta(_exits(6, step_days=2), 6, min_required=30, since=since, now=NOW)
    assert out["observed_weeks"] == pytest.approx(3.0)
    assert out["trades_per_week"] == pytest.approx(2.0)
    assert out["window_start"] == since.isoformat()
    assert out["status"] == "projected"
    assert out["projected_date"] == (NOW + timedelta(weeks=12)).date().isoformat()


def test_closes_outside_the_window_do_not_count_toward_pace():
    exits = _exits(3) + [NOW - timedelta(weeks=6)]  # one old close
    out = kp.pace_and_eta(exits, 4, min_required=30, since=None, now=NOW, window_weeks=4)
    assert out["n_closed_in_window"] == 3
    assert out["trades_per_week"] == pytest.approx(0.75)


def test_zero_pace_is_unavailable_never_a_date():
    out = kp.pace_and_eta([NOW - timedelta(weeks=8)], 1, min_required=30, since=None, now=NOW)
    assert out["status"] == "unavailable"
    assert out["projected_date"] is None
    assert out["trades_per_week"] == 0.0
    assert "pace is 0" in out["reason"]


def test_too_few_weeks_of_data_is_unavailable():
    # The live situation on 2026-11-25: sample started 2026-11-17, ~1.1 weeks in.
    now = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
    out = kp.pace_and_eta([now - timedelta(days=1)] * 4, 4, min_required=30,
                          since="2026-11-17", now=now)
    assert out["status"] == "unavailable"
    assert out["projected_date"] is None
    assert out["observed_weeks"] < kp.DEFAULT_MIN_WEEKS
    assert "weeks of data" in out["reason"]
    assert out["trades_per_week"] is not None  # the measured pace is still shown


def test_sample_start_in_the_future_is_unavailable():
    out = kp.pace_and_eta([], 0, min_required=30, since=NOW + timedelta(days=3), now=NOW)
    assert out["status"] == "unavailable" and out["projected_date"] is None
    assert out["trades_per_week"] is None


def test_reached_when_nothing_is_needed():
    out = kp.pace_and_eta(_exits(5), 30, min_required=30, since=None, now=NOW)
    assert out["status"] == "reached"
    assert out["trades_needed"] == 0
    assert out["projected_date"] is None


def test_future_dated_and_unparseable_exits_are_ignored():
    exits = _exits(4, step_days=7) + [NOW + timedelta(days=2), "not-a-date", None]
    out = kp.pace_and_eta(exits, 4, min_required=30, since=None, now=NOW)
    assert out["n_closed_in_window"] == 4
    assert out["n_exit_unknown"] == 2


def test_empty_since_means_no_cut():
    out = kp.pace_and_eta(_exits(4, step_days=7), 4, min_required=30, since="", now=NOW)
    assert out["kelly_sample_start_date"] is None
    assert out["observed_weeks"] == pytest.approx(4.0)


# ---------------------------------------------------------------------------
# collector: same ledger, filter and constants as Kelly
# ---------------------------------------------------------------------------
def _ledger(rows):
    return pd.DataFrame(rows, columns=["strategy", "symbol", "side", "entry_price", "exit_price",
                                       "entry_ts", "exit_ts"])


def _row(strategy, entry, exit_, *, symbol="AAA", entry_price=10.0):
    return [strategy, symbol, "long", entry_price, 10.5, entry.isoformat(), exit_.isoformat()]


def test_collector_counts_like_kelly(monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "KELLY_SAMPLE_START_DATE", "2026-11-17")
    monkeypatch.setattr(settings, "MODEL_TRADE_STRATEGIES", ["main_pipeline"])
    cut = datetime(2026, 11, 17, tzinfo=timezone.utc)
    rows = [_row("main_pipeline", cut + timedelta(days=i), cut + timedelta(days=i + 1),
                 symbol=f"S{i}") for i in range(6)]
    rows += [
        _row("main_pipeline", cut - timedelta(days=2), cut + timedelta(days=1)),   # entered before the cut
        _row("Manual Trade", cut + timedelta(days=1), cut + timedelta(days=2)),     # not allowlisted
        _row("module/value", cut + timedelta(days=1), cut + timedelta(days=2)),     # sleeve: never Kelly
        _row("main_pipeline", cut + timedelta(days=1), cut + timedelta(days=2), entry_price=0.0),  # unusable
        _row("main_pipeline", cut + timedelta(days=1), cut + timedelta(days=2), symbol="AAPL 2026-12-18 $200 C"),
    ]
    df = _ledger(rows)
    now = cut + timedelta(weeks=3)
    out = kp.collect_kelly_pace(df, now=now)
    assert out["n_sample"] == 6
    assert out["kelly_min_trades"] == kelly.MIN_TRADES_REQUIRED  # read from the code
    assert out["trades_needed"] == kelly.MIN_TRADES_REQUIRED - 6
    assert out["kelly_sample_start_date"] == "2026-11-17"
    assert out["trades_per_week"] == pytest.approx(2.0)
    # Kelly's own helper sees the same sample size.
    _w, n_sample, _n_all, _tag = kelly.aggregate_kelly_lower_bound(df, fraction=0.5, cap=0.2)
    assert n_sample == out["n_sample"]


def test_collector_reads_the_kelly_start_date_setting(monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "KELLY_SAMPLE_START_DATE", "")
    out = kp.collect_kelly_pace(_ledger([]), now=NOW)
    assert out["kelly_sample_start_date"] is None
    assert out["n_sample"] == 0 and out["status"] == "unavailable"


def test_collector_never_raises_on_a_bad_frame():
    out = kp.collect_kelly_pace(pd.DataFrame({"x": [1]}), now=NOW)
    assert out["status"] == "unavailable"
    assert out["projected_date"] is None and "missing columns" in out["reason"]


def test_collector_default_reads_the_transactions_store(monkeypatch):
    import transactions_store as ts

    monkeypatch.setattr(ts.TransactionsStore, "closed_trades_df", lambda self: _ledger([]))
    out = kp.collect_kelly_pace(now=NOW)
    assert out["n_sample"] == 0 and out["status"] == "unavailable"


# ---------------------------------------------------------------------------
# wiring: feature_freeze_status --json and the paper-outcomes payload
# ---------------------------------------------------------------------------
def test_feature_freeze_status_json_carries_kelly_pace(monkeypatch, capsys):
    import data.paper_account_store as pas
    from scripts import feature_freeze_status as ffs

    monkeypatch.setattr(pas.PaperAccountStore, "get_full_closed_trades", lambda self, **kw: [])
    monkeypatch.setattr(pas.PaperAccountStore, "open_position_symbols", lambda self, sid: set())
    monkeypatch.setattr(kp, "collect_kelly_pace", lambda *a, **k: {
        "status": "projected", "reason": "x", "n_sample": 12, "kelly_min_trades": 30,
        "trades_needed": 18, "trades_per_week": 3.0, "observed_weeks": 4.0,
        "kelly_sample_start_date": "2026-11-17", "projected_date": "2027-01-20"})
    ffs.main(["--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["kelly_pace"]["projected_date"] == "2027-01-20"
    ffs.main([])
    text = capsys.readouterr().out
    assert "Kelly sample: 12 of 30" in text and "2027-01-20" in text


def test_format_kelly_pace_unavailable_says_why():
    from scripts.feature_freeze_status import format_kelly_pace

    line = format_kelly_pace(kp.pace_and_eta([], 0, min_required=30, since=None, now=NOW))
    assert "projected date unavailable" in line and "pace is 0" in line
    assert "unavailable" in format_kelly_pace(None)


def test_paper_outcomes_payload_carries_kelly_pace(monkeypatch, tmp_path):
    import sqlite3

    from pilots import paper_outcomes as po

    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    monkeypatch.setattr(kp, "collect_kelly_pace", lambda *a, **k: {"status": "unavailable", "reason": "r"})
    out = po.compute_paper_outcomes(db_url=f"sqlite:///{path}")
    assert out["kelly_pace"] == {"status": "unavailable", "reason": "r"}
    assert "kelly_pace" not in po.compute_paper_outcomes(db_url=f"sqlite:///{path}", include_kelly_pace=False)
    # the error fallback carries it too
    bad = po.compute_paper_outcomes(db_url=f"sqlite:///{tmp_path / 'nope' / 'x.db'}")
    assert bad.get("error") and bad["kelly_pace"]["status"] == "unavailable"
