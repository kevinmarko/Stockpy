"""data/advice_call_store.py: one honest row per call, dated without lookahead."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pandas as pd
import pytest
from sqlalchemy import inspect, text

from data.advice_call_store import (
    OUTCOME_COLUMNS,
    SCORE_COLUMNS,
    AdviceCallRow,
    AdviceCallStore,
    base_session_date,
    settings_fingerprint,
)

DAY = date(2027, 1, 4)
AT = datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def store(tmp_path):
    return AdviceCallStore(f"sqlite:///{tmp_path / 'advice.db'}")


def _call(symbol="AAPL", action="BUY", **extra):
    return {"symbol": symbol, "action": action, "headline": "Watch only: not proven", "conviction": 0.7,
            "position_pct": 0.0, "price": 190.5, "is_held": False, "rationale": "why", "settings_hash": "h1", **extra}


def _rows(store):
    with store.engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text("select * from advice_calls order by id"))]


# ── When a call is measured from ─────────────────────────────────────────────

@pytest.mark.parametrize("utc, base", [
    ("2027-01-04T14:00", "2027-01-04"),  # Mon 09:00 ET, before the open
    ("2027-01-04T20:59", "2027-01-04"),  # 15:59 ET
    ("2027-01-04T21:00", "2027-01-05"),  # 16:00 ET: today's close is already known
    ("2027-01-05T03:00", "2027-01-05"),  # Mon 22:00 ET
    ("2027-01-09T15:00", "2027-01-11"),  # Saturday
    ("2026-11-27T17:30", "2026-11-27"),  # Black Friday 12:30 ET, a 13:00 close
    ("2026-11-27T18:05", "2026-11-30"),  # 13:05 ET, closed already
    ("2026-12-25T15:00", "2026-12-28"),  # Christmas
])
def test_base_session_is_the_first_close_after_the_call(utc, base):
    assert base_session_date(datetime.fromisoformat(utc)).isoformat() == base


def test_no_calendar_means_no_date(monkeypatch):
    import shared.market_hours as mh

    monkeypatch.setattr(mh, "is_nyse_trading_day", lambda day: None)
    assert base_session_date(AT) is None


# ── Writes ───────────────────────────────────────────────────────────────────

def test_round_trip_and_first_write_wins(store):
    assert store.record_calls([_call()], session_date=DAY, decided_at=AT, settings_row=("h1", "{}")) == 1
    later = _call(conviction=0.99, price=1.0)
    assert store.record_calls([later, _call(action="HOLD")], session_date=DAY, decided_at=AT) == 1
    buy, hold = _rows(store)
    assert (buy["symbol"], buy["action"], buy["conviction"], buy["price"]) == ("AAPL", "BUY", 0.7, 190.5)
    assert buy["session_date"] == "2027-01-04" and hold["action"] == "HOLD"
    assert all(buy[c] is None for c in OUTCOME_COLUMNS) and buy["fill_status"] is None
    assert store.record_calls([later], session_date=date(2027, 1, 5), decided_at=AT) == 1


def test_missing_values_stay_null(store):
    store.record_calls([_call(is_held=None, price=float("nan"), conviction=None, score=float("inf"),
                              score_components={"rsi": 1.5, "news": float("nan")})],
                       session_date=DAY, decided_at=AT)
    row = _rows(store)[0]
    assert row["is_held"] is None and row["price"] is None and row["conviction"] is None and row["score"] is None
    assert json.loads(row["score_components_json"]) == {"news": None, "rsi": 1.5}


def test_junk_calls_are_not_stored(store):
    bad = [_call(symbol=""), _call(action="RISK REDUCE"), _call(action=None)]
    assert store.record_calls(bad, session_date=DAY, decided_at=AT) == 0
    assert _rows(store) == []


def test_same_call_twice_in_one_batch_is_one_row(store):
    assert store.record_calls([_call("aapl"), _call("AAPL ")], session_date=DAY, decided_at=AT) == 1


def test_settings_are_stored_once_per_distinct_set(store):
    for i, h in enumerate(("h1", "h1", "h2")):
        store.record_calls([_call(f"S{i}")], session_date=DAY, decided_at=AT, settings_row=(h, f'{{"x": "{h}"}}'))
    with store.engine.connect() as conn:
        assert [r[0] for r in conn.execute(text("select settings_hash from advice_settings order by 1"))] == ["h1", "h2"]


def test_fills_never_replace_a_measured_value(store):
    store.record_calls([_call()], session_date=DAY, decided_at=AT)
    row_id = int(store.pending_fills()["id"].iloc[0])
    assert store.apply_fills([{"id": row_id, "fill_status": "pending", "fwd_ret_5d": 0.02, "spy_ret_5d": 0.01}],
                             filled_at=AT) == 1
    store.apply_fills([{"id": row_id, "fill_status": "filled", "fwd_ret_5d": 9.0, "fwd_ret_20d": 0.03,
                        "spy_ret_20d": float("nan")}], filled_at=AT)
    row = _rows(store)[0]
    assert (row["fwd_ret_5d"], row["spy_ret_5d"], row["fwd_ret_20d"]) == (0.02, 0.01, 0.03)
    assert row["spy_ret_20d"] is None and row["fill_status"] == "filled"
    assert store.pending_fills().empty


def test_readonly_store_refuses_to_write(tmp_path, store):
    ro = AdviceCallStore(f"sqlite:///{tmp_path / 'advice.db'}", readonly=True)
    with pytest.raises(RuntimeError):
        ro.record_calls([_call()], session_date=DAY, decided_at=AT)
    with pytest.raises(RuntimeError):
        ro.apply_fills([{"id": 1, "fill_status": "filled"}], filled_at=AT)
    assert list(ro.score_frame().columns) == SCORE_COLUMNS


def test_unreadable_is_not_empty_when_strict(store):
    AdviceCallRow.__table__.drop(store.engine)
    assert store.score_frame().empty
    with pytest.raises(Exception):
        store.score_frame(strict=True)


def test_only_adds_tables(tmp_path):
    """The migration touches nothing that already exists, so dropping the two
    tables undoes it."""
    url = f"sqlite:///{tmp_path / 'live.db'}"
    from sqlalchemy import create_engine

    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("create table entry_decisions (id integer primary key, reason text)"))
        conn.execute(text("insert into entry_decisions (reason) values ('kept')"))
    AdviceCallStore(url)
    assert set(inspect(engine).get_table_names()) == {"entry_decisions", "advice_calls", "advice_settings"}
    with engine.connect() as conn:
        assert conn.execute(text("select reason from entry_decisions")).scalar() == "kept"
        assert [c["name"] for c in inspect(engine).get_columns("entry_decisions")] == ["id", "reason"]


# ── Settings fingerprint ─────────────────────────────────────────────────────

def test_fingerprint_moves_with_a_setting_and_holds_no_secret():
    from shared.env_io import ALLOWED_KEYS, SECRET_KEYS

    values = {name: f"value-of-{name}" for name in (*ALLOWED_KEYS, *SECRET_KEYS)}
    digest, payload = settings_fingerprint(SimpleNamespace(**values), {"advisory": {"kelly_cap": 0.2}})
    stored = json.loads(payload)["settings"]
    assert stored["KELLY_FRACTION"] == "value-of-KELLY_FRACTION"
    assert not set(stored) & set(SECRET_KEYS)
    assert not [n for n in stored if any(w in n for w in ("TOKEN", "SECRET", "PASSWORD", "EMAIL", "URL", "TOPIC"))]
    again, _ = settings_fingerprint(SimpleNamespace(**values), {"advisory": {"kelly_cap": 0.2}})
    moved, _ = settings_fingerprint(SimpleNamespace(**{**values, "KELLY_FRACTION": 1}), {"advisory": {"kelly_cap": 0.2}})
    assert digest == again != moved


def test_real_settings_serialise():
    from settings import settings

    digest, payload = settings_fingerprint(settings)
    assert len(digest) == 16 and isinstance(json.loads(payload)["settings"], dict)


def test_frame_types_survive_an_empty_table(store):
    frame = store.score_frame()
    assert isinstance(frame, pd.DataFrame) and list(frame.columns) == SCORE_COLUMNS
