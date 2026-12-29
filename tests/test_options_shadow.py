"""Runner, step, isolation and status script of study O1."""
from __future__ import annotations

import ast
import asyncio
import logging
import subprocess
import sys
from collections import namedtuple
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from data.option_symbols import black_scholes_price
from data.options_snapshot_store import FINAL_COLUMNS, OptionsSnapshotStore
from execution import options_shadow as runner
from settings import settings

REPO = Path(__file__).resolve().parents[1]
FEB = date(2027, 2, 19)
JAN15 = date(2027, 1, 15)
# 2027-01-13 10:30 ET: Feb 19 is 37 DTE.
NOW = datetime(2027, 1, 13, 15, 30, tzinfo=timezone.utc)
Chain = namedtuple("Chain", "calls puts underlying")


class YFRateLimitError(Exception):
    pass


class Provider:
    """``chain_provider``: fixed chains priced at one volatility."""

    def __init__(self, now=NOW, spot=700.0, expiries=(JAN15, date(2027, 1, 20), FEB, date(2027, 4, 16)),
                 quote_age=60.0, fail=(), rate_limit=(), half=0.01,
                 half_quote=0.1, zero=False):
        self.now, self.spot, self.expiries, self.half = now, spot, expiries, half
        self.quote_age, self.fail, self.rate_limit = quote_age, set(fail), set(rate_limit)
        self.half_quote, self.zero = half_quote, zero
        self.requested = []

    def open_chain(self, symbol):
        assert symbol == "SPY"
        return self

    def expirations(self):
        return [d.isoformat() for d in self.expiries]

    def chain(self, text):
        day = date.fromisoformat(text)
        self.requested.append(day)
        if day in self.rate_limit:
            raise YFRateLimitError("Too Many Requests")
        if day in self.fail:
            raise ConnectionError("boom")
        t = max((day - self.now.date()).days, 1) / 365.0
        rows = []
        for strike in range(500, 905, 5):
            mid = black_scholes_price(self.spot, strike, t, 0.18, "put", 0.045)
            rows.append({"strike": float(strike), "bid": max(round(mid - self.half, 4), 0.0),
                         "ask": round(mid + self.half, 4), "lastPrice": float("nan"),
                         "lastTradeDate": pd.Timestamp(self.now), "impliedVolatility": 0.18,
                         "volume": float("nan"), "openInterest": 10})
        if self.zero:
            rows = [{**r, "bid": 0.0, "ask": 0.0} for r in rows]
        underlying = {"regularMarketPrice": self.spot, "bid": self.spot - self.half_quote,
                      "ask": self.spot + self.half_quote,
                      "regularMarketTime": int((self.now - timedelta(seconds=self.quote_age)).timestamp())}
        return Chain(pd.DataFrame(rows[:2]), pd.DataFrame(rows), underlying)


#: Every quarterly dividend the test windows can expect.
DIVS = ((date(2026, 12, 18), 2.0), (date(2027, 3, 19), 1.8))
RATE = 0.0431


def _rate(session):
    return session - timedelta(days=1), RATE


def _run(store, now=NOW, provider=None, divs=DIVS, closes=None, rate_fn=_rate, may_persist=lambda: True, **kw):
    clock = [0.0]

    def sleep(seconds):
        clock[0] += seconds

    return runner.run_options_shadow(
        may_persist=may_persist, now=now, store=store,
        chain_provider=provider or Provider(now=now),
        dividends_fn=lambda: None if divs is None else list(divs),
        close_fn=lambda d: (closes or {}).get(d), rate_fn=rate_fn,
        monotonic=lambda: clock[0], sleep=sleep, **kw)


@pytest.fixture
def store():
    return OptionsSnapshotStore()


def _outcomes(store):
    return {(r["session_date"], r["arm"], r["phase"]): (r["outcome"], r["reason"]) for r in store.runs()}


def _reopen_decisions(store):
    """The state a crash right after the snapshot write leaves."""
    with store.engine.begin() as conn:
        conn.exec_driver_sql("delete from option_shadow_runs where arm != 'recorder'")
        conn.exec_driver_sql("delete from option_shadow_trades")


def test_records_a_snapshot_and_opens_both_arms(store):
    provider = Provider()
    report = _run(store, provider=provider)
    assert report["ran"] and report["snapshot"] == "ok" and report["entered"] == ["put", "spread"]
    # April is past the 60-day horizon; Wednesday the 20th is not a weekly Friday.
    assert provider.requested == [FEB, JAN15]  # the enterable monthly first
    snap = store.get_snapshot("SPY", date(2027, 1, 13))
    assert (snap["underlying_bid"], snap["underlying_ask"]) == (699.9, 700.1)
    strikes = [q["strike"] for q in snap["quotes"] if q["right"] == "P"]
    assert min(strikes) == 525.0 and max(strikes) == 805.0  # 75% to 115%
    assert snap["quotes"][0]["last"] is None and snap["quotes"][0]["volume"] is None
    put, spread = store.trades()
    assert put["short_strike"] == 700.0 and put["control_entry_price"] == 700.1
    assert spread["long_strike"] == spread["short_strike"] - 5


def test_second_cycle_of_a_session_is_a_no_op(store):
    _run(store)
    provider = Provider(now=NOW + timedelta(minutes=5), spot=650.0)
    report = _run(store, now=NOW + timedelta(minutes=5), provider=provider)
    assert provider.requested == [] and report["entered"] == [] and report["snapshot"] is None
    assert len(store.trades()) == 2 and len(store.runs()) == 3  # snapshot, two entries


def test_no_entry_before_the_start_date_but_recording_starts_at_once(store):
    now = datetime(2026, 12, 23, 16, 0, tzinfo=timezone.utc)
    report = _run(store, now=now, provider=Provider(now=now, expiries=(JAN15, FEB)))
    assert report["snapshot"] == "ok" and report["entered"] == [] and store.trades() == []


@pytest.mark.parametrize("now", [
    datetime(2027, 1, 13, 14, 45, tzinfo=timezone.utc),   # 09:45 ET
    datetime(2027, 1, 13, 21, 0, tzinfo=timezone.utc),    # 16:00 ET
    datetime(2027, 1, 16, 16, 0, tzinfo=timezone.utc),    # Saturday
    datetime(2027, 1, 1, 16, 0, tzinfo=timezone.utc),     # holiday
    datetime(2026, 12, 24, 18, 30, tzinfo=timezone.utc),  # half day, 13:30 ET
])
def test_nothing_is_fetched_outside_the_window(store, now):
    provider = Provider(now=now)
    _run(store, now=now, provider=provider)
    assert provider.requested == [] and store.snapshot_sessions("SPY") == []


@pytest.mark.parametrize("provider,reason", [
    (Provider(rate_limit=(FEB,)), "rate_limited"),
    (Provider(quote_age=21 * 60), "stale_underlying_quote"),
    (Provider(fail=(JAN15, FEB)), "no_expiry_returned"),
    (Provider(expiries=()), "no_expiries_listed"),
    (Provider(fail=(FEB,)), "put_monthly_expiry_missing"),
    (Provider(zero=True), "no_two_sided_put_near_spot"),
    (Provider(half_quote=5.0), "underlying_spread_too_wide"),
    (Provider(half_quote=-0.1), "underlying_quote_crossed"),
])
def test_rejected_snapshot_stores_nothing_and_is_retried(store, provider, reason, caplog):
    with caplog.at_level(logging.WARNING):
        report = _run(store, provider=provider)
    assert report["snapshot"] == reason and reason in caplog.text
    assert store.snapshot_sessions("SPY") == [] and store.trades() == []
    key = (NOW.date(), "recorder", "snapshot")
    assert _outcomes(store) == {key: ("rejected", reason)}
    assert _run(store)["snapshot"] == "ok" and _outcomes(store)[key] == ("stored", None)


def test_missing_quote_time_is_rejected(store):
    class NoTime(Provider):
        def chain(self, text):
            chain = super().chain(text)
            chain.underlying.pop("regularMarketTime")
            return chain

    assert _run(store, provider=NoTime())["snapshot"] == "no_underlying_quote"


@pytest.mark.parametrize("field, value", [("bid", 0.0), ("ask", None)])
def test_a_rejected_quote_logs_the_values_yahoo_sent(store, caplog, field, value):
    """2026-12-28: every SPY snapshot was rejected as incomplete and nothing said which field."""
    class Broken(Provider):
        def chain(self, text):
            chain = super().chain(text)
            chain.underlying[field] = value
            chain.underlying["marketState"] = "REGULAR"
            return chain

    with caplog.at_level("WARNING"):
        assert _run(store, provider=Broken())["snapshot"] == "underlying_quote_incomplete"
    line = next(r.getMessage() for r in caplog.records if "SPY quote rejected" in r.getMessage())
    assert f"{field}={value!r}" in line and "price=" in line and "REGULAR" in line


def test_partial_chain_is_marked_and_listed(store):
    assert _run(store, provider=Provider(fail=(JAN15,)))["snapshot"] == "partial"
    snap = store.get_snapshot("SPY", date(2027, 1, 13))
    assert snap["status"] == "partial" and snap["missing_expiries"] == '["2027-01-15"]'


def test_pacing_and_budget(store):
    clock, sleeps = [0.0], []

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    class Slow(Provider):
        def chain(self, text):
            clock[0] += 70.0
            return super().chain(text)

    report = runner.run_options_shadow(
        may_persist=lambda: True, now=NOW, store=store, chain_provider=Slow(),
        dividends_fn=lambda: [], close_fn=lambda d: None, rate_fn=_rate, monotonic=lambda: clock[0], sleep=sleep)
    assert sleeps == [1.0] and report["snapshot"] == "partial"


def test_quote_fn_overrides_the_payload_quote(store):
    _run(store, quote_fn=lambda s: (699.7, 700.3))
    assert store.trades()[0]["control_entry_price"] == 700.3


def test_expired_trade_stays_pending_without_a_close_then_settles_with_the_expiry_dividend(store):
    _run(store)
    after = datetime(2027, 2, 22, 22, 0, tzinfo=timezone.utc)  # Monday after expiry
    report = _run(store, now=after)
    assert report["settled"] == []
    assert {t["pending_reason"] for t in store.trades()} == {"settlement_pending"}
    # Dividend goes ex on the expiry Friday: credited.
    report = _run(store, now=after, closes={FEB: 690.0}, divs=[*DIVS, (FEB, 2.0)])
    assert report["settled"] == report["finalized"] == ["put", "spread"] and report["closes"] == ["2027-02-19"]
    put = store.trades()[0]
    assert put["status"] == "closed" and put["pending_reason"] is None
    assert put["settle_close"] == 690.0 and put["dividends_per_share"] == 2.0
    assert put["option_pnl"] == pytest.approx((put["entry_short_bid"] - 10.0) * 100 - 0.65)
    assert put["control_pnl"] == pytest.approx(put["control_shares"] * (690.0 - 700.1 + 2.0))


def test_unavailable_dividends_keep_a_trade_pending(store):
    _run(store)
    after = datetime(2027, 2, 22, 22, 0, tzinfo=timezone.utc)
    _run(store, now=after, closes={FEB: 690.0}, divs=None)
    assert {t["pending_reason"] for t in store.trades()} == {"dividends_unavailable"}
    assert {t["status"] for t in store.trades()} == {"exited"}
    assert {t["settle_close"] for t in store.trades()} == {690.0}


def test_a_trade_expiring_today_is_untouched_until_todays_close_is_in(store):
    """Mid-session on expiry day a trade is not pending: it has not expired."""
    _run(store)
    midday = datetime(2027, 2, 19, 17, 0, tzinfo=timezone.utc)
    report = _run(store, now=midday, provider=Provider(now=midday, expiries=(FEB, date(2027, 3, 19)), half_quote=5.0),
                  closes={FEB: 690.0})
    assert report["settled"] == [] and report["pending"] == [] and report["closes"] == []
    assert {(t["status"], t["pending_reason"]) for t in store.trades()} == {("open", None)}
    evening = datetime(2027, 2, 19, 21, 30, tzinfo=timezone.utc)
    report = _run(store, now=evening, closes={FEB: 690.0})
    assert report["settled"] == ["put", "spread"]


def test_an_exit_debit_above_the_width_keeps_the_trade_and_is_retried_next_session(store):
    _run(store)
    day = datetime(2027, 1, 29, 16, 0, tzinfo=timezone.utc)
    report = _run(store, now=day, provider=Provider(now=day, half=4.0))  # debit = 5-wide value + 8
    assert "spread:debit_above_width" in report["skipped"] and report["exited"] == []
    assert _outcomes(store)[day.date(), "spread", "exit"] == ("not_priced", "debit_above_width")
    assert [t["status"] for t in store.trades()] == ["open", "open"]
    monday = datetime(2027, 2, 1, 16, 0, tzinfo=timezone.utc)
    assert _run(store, now=monday, provider=Provider(now=monday))["exited"] == ["spread"]


def test_todays_close_is_captured_from_1630_et_only(store):
    closes = {date(2027, 1, 13): 701.0}
    early = datetime(2027, 1, 13, 21, 10, tzinfo=timezone.utc)  # 16:10 ET
    assert _run(store, now=early, closes=closes)["closes"] == []
    late = datetime(2027, 1, 13, 21, 30, tzinfo=timezone.utc)
    assert _run(store, now=late, closes=closes)["closes"] == ["2027-01-13"]
    assert _run(store, now=late, closes={date(2027, 1, 13): 1.0})["closes"] == []
    assert store.get_close("SPY", date(2027, 1, 13)) == 701.0


def test_spread_exits_on_a_later_sessions_snapshot(store):
    _run(store)
    day = datetime(2027, 1, 29, 16, 0, tzinfo=timezone.utc)  # 21 DTE
    report = _run(store, now=day, provider=Provider(now=day))
    assert report["exited"] == ["spread"]
    spread = [t for t in store.trades() if t["arm"] == "spread"][0]
    assert spread["exit_reason"] == "time_21dte" and spread["control_exit_price"] == 699.9
    assert spread["status"] == "closed"
    # The arm re-enters only if a monthly in 30..45 DTE exists (Mar 19 = 49: none).
    assert report["skipped"] == ["spread:no_monthly_expiry"]


def test_a_late_cycle_never_decides_on_the_mornings_snapshot(store):
    """A crash after the snapshot write: no trade on the old prices, and each
    arm gets a visible outcome."""
    _run(store)
    _reopen_decisions(store)
    later = NOW + timedelta(minutes=21)
    report = _run(store, now=later, provider=Provider(now=later))
    assert store.trades() == [] and report["entered"] == []
    for arm in ("put", "spread"):
        assert _outcomes(store)[NOW.date(), arm, "entry"] == ("missed", "not_decided_in_time")
    assert len(report["missed"]) == 2


def test_a_restart_while_the_snapshot_is_fresh_still_decides(store):
    _run(store)
    _reopen_decisions(store)
    later = NOW + timedelta(minutes=19)
    assert _run(store, now=later)["entered"] == ["put", "spread"]


def test_a_due_spread_exit_never_decided_is_recorded_missed_on_a_later_day(store):
    _run(store)
    day = datetime(2027, 1, 29, 16, 0, tzinfo=timezone.utc)
    _run(store, now=day, provider=Provider(now=day, half_quote=5.0))  # rejected all day
    _run(store, now=datetime(2027, 1, 30, 16, 0, tzinfo=timezone.utc))
    seen = _outcomes(store)
    assert seen[day.date(), "recorder", "snapshot"] == ("missed", "underlying_spread_too_wide")
    assert seen[day.date(), "spread", "exit"] == ("missed", "no_snapshot")
    assert seen[date(2027, 1, 28), "recorder", "snapshot"] == ("missed", "no_cycle_in_window")
    # Both arms were in a trade: no entry was due.
    assert (day.date(), "spread", "entry") not in seen and (day.date(), "put", "entry") not in seen
    assert all(t["status"] == "open" for t in store.trades())


def test_missed_snapshot_is_final_only_after_the_close(store):
    _run(store, provider=Provider(zero=True))
    key = (NOW.date(), "recorder", "snapshot")
    assert _outcomes(store)[key][0] == "rejected"
    _run(store, now=datetime(2027, 1, 13, 21, 0, tzinfo=timezone.utc))
    assert _outcomes(store)[key] == ("missed", "no_two_sided_put_near_spot")
    assert _outcomes(store)[NOW.date(), "put", "entry"] == ("missed", "no_snapshot")


def test_an_arm_waiting_for_settlement_is_recorded_as_such(store):
    _run(store)
    _run(store, now=datetime(2027, 2, 22, 22, 0, tzinfo=timezone.utc))
    assert _outcomes(store)[date(2027, 2, 22), "put", "entry"] == ("missed", "awaiting_settlement")
    assert (FEB, "put", "entry") not in _outcomes(store)


@pytest.mark.parametrize("divs,reason", [
    (None, "dividends_unavailable"),
    (((date(2026, 12, 18), 2.0),), "expected_dividend_not_listed"),
    (((date(2026, 12, 18), 2.0), (date(2027, 3, 19), None)), "dividend_amount_missing"),
])
def test_a_trade_waits_for_an_unlisted_or_null_dividend(store, divs, reason):
    entry = datetime(2027, 2, 16, 16, 0, tzinfo=timezone.utc)
    mar = date(2027, 3, 19)
    _run(store, now=entry, provider=Provider(now=entry, expiries=(mar,)))
    after = datetime(2027, 3, 22, 22, 0, tzinfo=timezone.utc)
    report = _run(store, now=after, closes={mar: 690.0}, divs=divs)
    assert report["finalized"] == [] and f"put:{reason}" in report["pending"]
    put = store.trades()[0]
    assert (put["status"], put["pending_reason"]) == ("exited", reason)
    assert put["option_pnl"] is None and put["dividends_cash"] is None
    _run(store, now=after)
    put = store.trades()[0]
    assert put["status"] == "closed" and put["dividends_per_share"] == 1.8
    assert put["pending_reason"] is None


def test_a_spread_exit_is_saved_at_once_and_never_changes(store):
    _run(store)
    day = datetime(2027, 1, 29, 16, 0, tzinfo=timezone.utc)
    report = _run(store, now=day, provider=Provider(now=day), divs=None)
    assert report["exited"] == ["spread"] and report["finalized"] == []
    before = [t for t in store.trades() if t["arm"] == "spread"][0]
    assert before["status"] == "exited" and before["pending_reason"] == "dividends_unavailable"
    assert None not in (before["exit_short_ask"], before["exit_long_bid"], before["control_exit_price"])
    # Hours later the market moved; only the final columns are filled.
    later = day + timedelta(hours=3)
    assert _run(store, now=later, provider=Provider(now=later, spot=600.0))["finalized"] == ["spread"]
    after = [t for t in store.trades() if t["arm"] == "spread"][0]
    changed = {k for k in after if after[k] != before[k]}
    assert changed == FINAL_COLUMNS | {"status", "pending_reason"}


def test_the_arm_may_reenter_while_the_old_exit_waits_for_dividends(store):
    _run(store)
    day = datetime(2027, 1, 29, 16, 0, tzinfo=timezone.utc)
    _run(store, now=day, provider=Provider(now=day), divs=None)
    entry = datetime(2027, 2, 9, 16, 0, tzinfo=timezone.utc)  # Mar 19 is 38 DTE
    report = _run(store, now=entry, provider=Provider(now=entry, expiries=(FEB, date(2027, 3, 19))), divs=None)
    assert report["entered"] == ["spread"]
    assert [t["status"] for t in store.trades() if t["arm"] == "spread"] == ["exited", "open"]


def test_financing_enters_d_and_the_raw_d_is_kept(store):
    _run(store)
    _run(store, now=datetime(2027, 2, 22, 22, 0, tzinfo=timezone.utc), closes={FEB: 690.0})
    for t in store.trades():
        base = 100 * t["short_strike"] if t["arm"] == "put" else 500.0
        financing = t["control_shares"] * 700.1 * RATE * 37 / 365
        assert t["short_rate"] == RATE and t["short_rate_date"] == date(2027, 1, 12)
        assert t["financing"] == pytest.approx(financing)
        raw = t["option_pnl"] - t["control_pnl"]
        assert t["d_raw_pct"] == pytest.approx(100 * raw / base)
        assert t["d_pct"] == pytest.approx(100 * (raw + financing) / base)


def test_no_rate_means_no_entry_until_one_is_read(store):
    report = _run(store, rate_fn=lambda s: None)
    assert report["snapshot"] == "ok" and report["entered"] == []
    assert report["skipped"] == ["put:no_short_rate", "spread:no_short_rate"]
    assert _run(store, now=NOW + timedelta(minutes=10))["entered"] == ["put", "spread"]


def test_a_day_without_a_rate_is_recorded_missed(store):
    _run(store, rate_fn=lambda s: None)
    _run(store, now=NOW + timedelta(hours=1), rate_fn=lambda s: None)
    assert _outcomes(store)[NOW.date(), "put", "entry"] == ("missed", "no_short_rate")


def test_the_rate_is_read_once_a_session_and_a_recent_one_covers_an_outage(store):
    calls = []

    def rate(session):
        calls.append(session)
        return _rate(session)

    _run(store, now=NOW - timedelta(days=1), provider=Provider(zero=True), rate_fn=rate)
    _run(store, now=NOW - timedelta(days=1), provider=Provider(zero=True), rate_fn=rate)
    assert calls == [date(2027, 1, 12)]
    assert _run(store, rate_fn=lambda s: None)["entered"] == ["put", "spread"]
    assert store.trades()[0]["short_rate_date"] == date(2027, 1, 11)


def test_short_rate_is_the_newest_published_before_the_session(monkeypatch):
    from data import fmp_client

    asked = []
    rows = [{"date": "2027-01-13", "month1": 9.0}, {"date": "2027-01-12", "month1": None},
            {"date": "2027-01-11", "month1": 4.31}, {"date": "2027-01-08", "month1": 4.0},
            {"date": "2026-12-01", "month1": 1.0}, "junk"]
    monkeypatch.setattr(fmp_client, "treasury_rates", lambda a, b: asked.append((a, b)) or rows)
    assert runner.fetch_short_rate(date(2027, 1, 13)) == (date(2027, 1, 11), pytest.approx(0.0431))
    assert asked == [("2027-01-06", "2027-01-12")]
    monkeypatch.setattr(fmp_client, "treasury_rates", lambda a, b: [])
    assert runner.fetch_short_rate(date(2027, 1, 13)) is None


def test_a_quote_dated_a_prior_session_is_rejected_at_any_age_limit(store, monkeypatch):
    monkeypatch.setattr(runner, "MAX_QUOTE_AGE_S", 10 * 86400)
    assert _run(store, provider=Provider(quote_age=86400))["snapshot"] == "stale_underlying_quote"


def _held_spread(store, expiry, short):
    store.record_decision(date(2027, 1, 12), "spread", "entry", "opened", trade={
        "arm": "spread", "underlying": "SPY", "entry_session": date(2027, 1, 12), "entry_snapshot_id": 1,
        "expiry": expiry, "short_strike": short, "long_strike": short - 5, "entry_short_bid": 5.0,
        "entry_long_ask": 4.0, "entry_credit": 1.0, "entry_fees": 1.3, "short_delta": -0.3,
        "long_delta": -0.28, "net_delta": 0.02, "control_shares": 2.0, "control_entry_price": 700.1,
        "short_rate": RATE, "short_rate_date": date(2027, 1, 11)})


def test_held_strikes_outside_the_band_are_kept(store):
    _held_spread(store, FEB, 510.0)
    _run(store)
    quotes = store.get_snapshot("SPY", NOW.date())["quotes"]
    assert {q["strike"] for q in quotes if q["strike"] < 525 and q["expiry"] == FEB} == {505.0, 510.0}
    assert not [q for q in quotes if q["strike"] < 525 and q["expiry"] != FEB]


def test_a_held_expiry_outside_the_recorded_set_is_kept_and_required(store):
    held = date(2027, 4, 14)  # a Wednesday past the 60-day horizon
    _held_spread(store, held, 650.0)
    days = (JAN15, FEB, held)
    assert _run(store, provider=Provider(expiries=days, fail=(held,)))["snapshot"] == "held_expiry_missing"
    provider = Provider(expiries=days)
    assert _run(store, provider=provider)["snapshot"] == "ok"
    assert provider.requested[0] == held
    assert held in {q["expiry"] for q in store.get_snapshot("SPY", NOW.date())["quotes"]}


@pytest.mark.parametrize("late", [True, False])
def test_an_unavailable_close_of_a_finished_session_is_warned_about(store, caplog, late):
    now = datetime(2027, 1, 13, 21, 30 if late else 10, tzinfo=timezone.utc)
    with caplog.at_level(logging.WARNING):
        _run(store, now=now)
    assert ("close of finished session 2027-01-13 unavailable" in caplog.text) is late


@pytest.mark.parametrize("allowed", [0, 1])
def test_abandoned_cycle_writes_nothing_more(store, allowed):
    """``allowed`` checks pass (0: the initial one fails), then the cycle is abandoned."""
    calls = []

    def may_persist():
        calls.append(1)
        return len(calls) <= allowed

    report = _run(store, may_persist=may_persist)
    assert report["reason"] == "stopped_or_write_not_allowed"
    assert store.snapshot_sessions("SPY") == [] and store.trades() == [] and store.runs() == []


def test_off_switch_and_never_raises(store, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(settings, "OPTIONS_SHADOW_ENABLED", False)
        assert _run(store)["ran"] is False and store.snapshot_sessions("SPY") == []

    def boom():
        raise RuntimeError("x")

    assert _run(store, may_persist=boom)["reason"] == "error:RuntimeError"


def test_raw_close_is_not_dividend_adjusted(monkeypatch):
    """Values from a live Yahoo read of SPY across its 2026-12-18 ex-date."""
    import yfinance

    seen = {}

    class Ticker:
        def __init__(self, symbol):
            pass

        def history(self, **kwargs):
            seen.update(kwargs)
            index = pd.DatetimeIndex(["2026-12-17"]).tz_localize("America/New_York")
            columns = {"Close": [719.140015], "Adj Close": [716.803040]}
            if kwargs.get("auto_adjust", True):
                columns = {"Close": columns["Adj Close"]}
            return pd.DataFrame(columns, index=index)

    monkeypatch.setattr(yfinance, "Ticker", Ticker)
    assert runner.fetch_raw_close(date(2026, 12, 17)) == 719.140015
    assert seen["auto_adjust"] is False
    assert runner.fetch_raw_close(date(2026, 12, 16)) is None


def test_dividends_are_raw_and_an_empty_answer_is_unavailable(monkeypatch):
    from data import fmp_client

    rows = [{"date": "2027-03-19", "dividend": None}, {"date": "2026-12-18", "dividend": 2.337, "adjDividend": 1.0},
            {"date": "2026-12-18", "dividend": 2.337}, {"date": "2026-09-18", "dividend": 1.0},
            {"date": "2026-09-18", "dividend": 2.0}, {"date": "bad", "dividend": 1}]
    monkeypatch.setattr(fmp_client, "dividends", lambda *a, **k: rows)
    # No amount, or two different ones for a date: kept as unknown, never dropped.
    assert runner.fetch_spy_dividends() == [
        (date(2026, 9, 18), None), (date(2026, 12, 18), 2.337), (date(2027, 3, 19), None)]
    monkeypatch.setattr(fmp_client, "dividends", lambda *a, **k: [])
    assert runner.fetch_spy_dividends() is None


MODULES = ["data/options_snapshot_store.py", "execution/options_shadow_rules.py",
           "execution/options_shadow.py", "execution/options_shadow_status.py",
           "scripts/options_shadow_status.py"]
FORBIDDEN = ("legacy", "execution.order_manager", "execution.fmp_paper_broker", "execution.broker",
             "data.paper_account_store", "transactions_store", "data.robinhood")


@pytest.mark.parametrize("path", MODULES)
def test_no_broker_order_or_account_import(path):
    names = []
    for node in ast.walk(ast.parse((REPO / path).read_text())):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names += [node.module or ""] + [f"{node.module}.{a.name}" for a in node.names]
    assert not [n for n in names if n.startswith(FORBIDDEN)]


def test_the_runner_never_loads_the_paper_store_or_a_broker():
    code = ("import sys, execution.options_shadow, data.market_data\n"
            "print([m for m in ('data.paper_account_store', 'execution.order_manager',"
            " 'execution.fmp_paper_broker', 'transactions_store') if m in sys.modules])")
    out = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True,
                         timeout=120, check=True)
    assert out.stdout.strip().splitlines()[-1] == "[]"


def _ctx(dry=False, synthetic=False):
    from pipeline.synthetic_gate import SYNTHETIC_FLAG_KEY

    return SimpleNamespace(force_account=dry, context_extras={SYNTHETIC_FLAG_KEY: synthetic})


@pytest.mark.parametrize("ctx,enabled,calls", [
    (_ctx(), True, 1), (_ctx(dry=True), True, 0), (_ctx(synthetic=True), True, 0), (_ctx(), False, 0),
])
def test_step_gates(monkeypatch, ctx, enabled, calls):
    from pipeline.production_steps import OptionsShadowStep

    seen = []
    monkeypatch.setattr(runner, "run_options_shadow", lambda **kw: seen.append(kw["may_persist"]()) or {})
    monkeypatch.setattr(settings, "OPTIONS_SHADOW_ENABLED", enabled)
    asyncio.run(OptionsShadowStep().run(ctx))
    assert seen == [True] * calls


def test_status_prints_counts_and_missing_sessions_but_no_pnl(store):
    from scripts.options_shadow_status import status

    _run(store)
    out = status(store, datetime(2027, 1, 15, 22, 0, tzinfo=timezone.utc))
    assert out["snapshots"] == 1 and out["missing_sessions"] == ["2027-01-14", "2027-01-15"]
    assert out["arms"]["put"] == {"open": 1, "exited": 0, "closed": 0}
    assert "pnl" not in str(out).lower() and "d_pct" not in str(out)
    assert out["needs_operator"] == []


def test_status_lists_missed_outcomes_and_a_trade_that_cannot_settle(store, capsys, monkeypatch):
    """An unscheduled closure on expiry: no close will ever exist."""
    from scripts import options_shadow_status as script

    _run(store)
    after = datetime(2027, 2, 24, 22, 0, tzinfo=timezone.utc)
    _run(store, now=after)
    out = script.status(store, after)
    assert [t["arm"] for t in out["needs_operator"]] == ["put", "spread"]
    assert {"session": "2027-02-24", "arm": "recorder", "phase": "snapshot",
            "reason": "no_cycle_in_window"} in out["missed"]
    real = script.status
    with monkeypatch.context() as m:  # main reads the real clock
        m.setattr(script, "status", lambda s: real(s, after))
        assert script.main([]) == 0
    text = capsys.readouterr().out
    assert "Needs an operator decision" in text and "missed" in text.lower()
    # Friday's expiry on Monday evening is only waiting.
    assert script.status(store, datetime(2027, 2, 22, 22, 0, tzinfo=timezone.utc))["needs_operator"] == []


def test_default_chain_provider_uses_one_ticker(monkeypatch):
    import yfinance

    from data.market_data import get_options_provider

    made = []

    class Ticker:
        options = ("2027-02-19",)

        def __init__(self, symbol):
            made.append(symbol)

        def option_chain(self, expiry):
            return expiry

    monkeypatch.setattr(yfinance, "Ticker", Ticker)
    chain = get_options_provider().open_chain("SPY")
    assert chain.expirations() == ["2027-02-19"] and chain.chain("2027-02-19") == "2027-02-19"
    assert made == ["SPY"]
