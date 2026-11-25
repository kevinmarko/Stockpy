"""tests/test_ext_hours_thin_name_stops.py

Extended-hours stops on thin names (2026-11-25): the quote book's exit spread
cap (``exit=True``), its detection-only stop check (``peek_stop_check``), the
``ext_price_rows`` stop-check column, the paper broker's exit-only spread
widening and the shadow ledger's view of a bid main_pipeline sent at
submission. The pipeline / rule-arm wiring is in
``tests/test_ext_hours_thin_name_stops_pipeline.py``.
"""
import asyncio
import math
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from execution import extended_quotes as eq
from execution.broker_base import OrderIntent, OrderSide, OrderStatus, OrderType
from execution.extended_quotes import ExtendedQuoteBook
from execution.fmp_paper_broker import FMPPaperBroker
from settings import settings

_ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 30, 17, 0, tzinfo=_ET).astimezone(timezone.utc)  # Monday, post session
POST_START = datetime(2026, 11, 30, 16, 0, tzinfo=_ET).astimezone(timezone.utc)


def _row(bid, ask, *, age_s=10.0, sym="AAA", bid_size=10, ask_size=10):
    ts = NOW - timedelta(seconds=age_s)
    return [{"symbol": sym, "bidPrice": bid, "askPrice": ask, "bidSize": bid_size,
             "askSize": ask_size, "timestamp": int(ts.timestamp() * 1000)}]


def _book(payload, **kw):
    calls = []

    def fetch(sym):
        calls.append(sym)
        return payload(sym) if callable(payload) else payload

    opts = dict(max_age_seconds=300, max_spread_bps=75, max_exit_spread_bps=300,
                stop_check_max_age_seconds=7200, stop_check_max_spread_bps=500)
    opts.update(kw)
    b = ExtendedQuoteBook(fetch=fetch, clock=lambda: NOW, **opts)
    b.calls = calls
    return b


# 200 bps spread around 100: bid 99.0, ask 101.0.
WIDE_200 = (99.0, 101.0)


# ---------------------------------------------------------------- exit spread cap
def test_exit_cap_admits_a_spread_the_entry_cap_rejects():
    b = _book(_row(*WIDE_200))
    assert b.get("AAA", not_before=POST_START) == (None, eq.EXT_SPREAD_TOO_WIDE)
    q, why = b.get("AAA", not_before=POST_START, exit=True)
    assert why is None and q.bid == 99.0
    q2, why2 = b.peek("AAA", not_before=POST_START, exit=True)
    assert why2 is None and q2.bid == 99.0
    assert b.peek("AAA", not_before=POST_START) == (None, eq.EXT_SPREAD_TOO_WIDE)
    assert b.calls == ["AAA"]  # the exit re-judgement never fetches


def test_exit_cap_still_rejects_wider_spreads():
    b = _book(_row(97.0, 103.0))  # ~600 bps
    assert b.get("AAA", not_before=POST_START, exit=True) == (None, eq.EXT_SPREAD_TOO_WIDE)


def test_exit_cap_keeps_the_age_rule():
    b = _book(_row(*WIDE_200, age_s=400))
    assert b.get("AAA", not_before=POST_START, exit=True) == (None, eq.EXT_STALE_QUOTE)


@pytest.mark.parametrize("bad", [10.0, 0.0, -5.0, float("nan")])
def test_exit_cap_never_tighter_than_the_entry_cap(bad):
    # 50 bps spread: usable at the 75 bps entry cap, so also for exits.
    b = _book(_row(99.75, 100.25), max_exit_spread_bps=bad)
    q, why = b.get("AAA", not_before=POST_START, exit=True)
    assert why is None and q is not None
    b2 = _book(_row(*WIDE_200), max_exit_spread_bps=bad)
    assert b2.get("AAA", not_before=POST_START, exit=True) == (None, eq.EXT_SPREAD_TOO_WIDE)


def test_exit_cap_defaults_from_settings(monkeypatch):
    monkeypatch.setattr(settings, "PAPER_EXT_EXIT_MAX_SPREAD_BPS", 150.0)
    b = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75, fetch=lambda s: _row(*WIDE_200),
                          clock=lambda: NOW)
    assert b.get("AAA", not_before=POST_START, exit=True) == (None, eq.EXT_SPREAD_TOO_WIDE)
    monkeypatch.setattr(settings, "PAPER_EXT_EXIT_MAX_SPREAD_BPS", 250.0)
    b = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75, fetch=lambda s: _row(*WIDE_200),
                          clock=lambda: NOW)
    assert b.get("AAA", not_before=POST_START, exit=True)[1] is None


def test_new_settings_ship_on_and_validate():
    from settings import Settings

    f = Settings.model_fields
    assert f["PAPER_EXT_EXIT_MAX_SPREAD_BPS"].default == 300.0
    assert f["PAPER_EXT_STOP_CHECK_MAX_AGE_SECONDS"].default == 7200.0
    assert f["PAPER_EXT_STOP_CHECK_MAX_SPREAD_BPS"].default == 500.0
    for key in ("PAPER_EXT_EXIT_MAX_SPREAD_BPS", "PAPER_EXT_STOP_CHECK_MAX_AGE_SECONDS",
                "PAPER_EXT_STOP_CHECK_MAX_SPREAD_BPS"):
        with pytest.raises(Exception):
            Settings.__pydantic_validator__.validate_assignment(Settings.model_construct(), key, 0.0)
    from shared.env_io import ALLOWED_KEYS

    assert {"PAPER_EXT_EXIT_MAX_SPREAD_BPS", "PAPER_EXT_STOP_CHECK_MAX_AGE_SECONDS",
            "PAPER_EXT_STOP_CHECK_MAX_SPREAD_BPS"} <= set(ALLOWED_KEYS)


# ---------------------------------------------------------------- stop check (detection only)
def test_stop_check_reads_an_old_standing_quote_the_fill_rules_reject():
    b = _book(_row(50.0, 50.2, age_s=30 * 60))
    b.prefetch(["AAA"], deadline_seconds=5, not_before=POST_START)
    assert b.peek("AAA", not_before=POST_START) == (None, eq.EXT_STALE_QUOTE)
    q, why = b.peek_stop_check("AAA", not_before=POST_START)
    assert why is None and q.bid == 50.0
    assert b.calls == ["AAA"]


@pytest.mark.parametrize("payload,not_before,reason", [
    (_row(50.0, 50.2, age_s=3 * 3600), POST_START - timedelta(hours=5), eq.EXT_STALE_QUOTE),
    (_row(50.0, 50.2, age_s=90 * 60), POST_START, eq.EXT_STALE_QUOTE),  # printed before 16:00
    (_row(47.0, 53.0, age_s=60), POST_START, eq.EXT_SPREAD_TOO_WIDE),  # ~1200 bps
    ([], POST_START, eq.EXT_NO_QUOTE),
])
def test_stop_check_still_rejects(payload, not_before, reason):
    b = _book(payload)
    b.prefetch(["AAA"], deadline_seconds=5, not_before=not_before)
    assert b.peek_stop_check("AAA", not_before=not_before) == (None, reason)


def test_stop_check_never_fetches():
    b = _book(_row(50.0, 50.2))
    assert b.peek_stop_check("AAA", not_before=POST_START) == (None, eq.EXT_NOT_FETCHED)
    assert b.calls == []


def test_stop_check_caps_never_tighter_than_fill_caps():
    b = _book(_row(99.0, 101.0, age_s=200), stop_check_max_age_seconds=1.0,
              stop_check_max_spread_bps=1.0)
    b.prefetch(["AAA"], deadline_seconds=5, not_before=POST_START)
    # age 200 s <= the 300 s fill cap; 200 bps <= the 300 bps exit cap.
    q, why = b.peek_stop_check("AAA", not_before=POST_START)
    assert why is None and q.bid == 99.0


# ---------------------------------------------------------------- ext_price_rows
def test_price_rows_exit_and_stop_check_columns():
    quotes = {"FRESH": _row(10.0, 10.05, sym="FRESH"), "WIDE": _row(*WIDE_200, sym="WIDE"),
              "OLD": _row(20.0, 20.1, age_s=1800, sym="OLD"), "NONE": []}
    b = _book(lambda s: quotes[s])
    syms = list(quotes)
    b.prefetch(syms, deadline_seconds=5, not_before=POST_START)
    rows = {s: {"Symbol": s, "Price": 1.0} for s in syms}

    plain, plain_why = eq.ext_price_rows(rows, b, syms, not_before=POST_START)
    assert math.isnan(plain["WIDE"]["Price"]) and plain_why["WIDE"] == eq.EXT_SPREAD_TOO_WIDE
    assert "Price_Stop_Check" not in plain["OLD"]

    out, why = eq.ext_price_rows(rows, b, syms, not_before=POST_START, exit=True, stop_check=True)
    assert out["FRESH"]["Price"] == 10.0 and out["FRESH"]["Price_Stop_Check"] == 10.0
    assert out["WIDE"]["Price"] == 99.0 and why["WIDE"] is None
    assert math.isnan(out["OLD"]["Price"]) and why["OLD"] == eq.EXT_STALE_QUOTE
    assert out["OLD"]["Price_Stop_Check"] == 20.0
    assert out["OLD"]["Stop_Check_Quote"]["bid"] == 20.0
    assert math.isnan(out["NONE"]["Price"]) and math.isnan(out["NONE"]["Price_Stop_Check"])
    assert out["OLD"]["Price_Regular_Close"] == 1.0
    assert rows["OLD"]["Price"] == 1.0  # the input rows are not mutated


def test_price_rows_with_a_source_without_exit_or_stop_check():
    class Plain:
        def peek(self, sym, *, not_before=None):
            return None, eq.EXT_STALE_QUOTE

    out, why = eq.ext_price_rows({"A": {"Price": 1.0}}, Plain(), ["A"], not_before=None,
                                 exit=True, stop_check=True)
    assert why["A"] == eq.EXT_STALE_QUOTE
    assert math.isnan(out["A"]["Price"]) and math.isnan(out["A"]["Price_Stop_Check"])


def test_fresh_exit_limit_uses_the_exit_cap():
    b = _book(_row(*WIDE_200))
    lim, touch, why = eq.fresh_exit_limit(b, "AAA", not_before=POST_START, wait_seconds=None)
    assert why is None and touch == 99.0 and lim < 99.0


def test_call_with_exit_only_passes_exit_to_sources_that_take_it():
    seen = []

    def no_exit(sym, *, not_before=None):
        seen.append(("plain", sym))
        return None, "x"

    def with_exit(sym, *, not_before=None, exit=False):
        seen.append(("exit", exit))
        return None, "y"

    def var_kw(sym, **kw):
        seen.append(("kw", kw.get("exit")))
        return None, "z"

    assert eq.call_with_exit(no_exit, "A", not_before=None) == (None, "x")
    assert eq.call_with_exit(with_exit, "A", not_before=None) == (None, "y")
    assert eq.call_with_exit(var_kw, "A", not_before=None) == (None, "z")
    assert seen == [("plain", "A"), ("exit", True), ("kw", True)]


# ---------------------------------------------------------------- paper broker
@pytest.fixture
def _post_clock(monkeypatch):
    monkeypatch.setattr("execution.fmp_paper_broker._wall_clock_utc", lambda: NOW)
    monkeypatch.setattr("shared.market_hours.is_us_market_open_now", lambda now: False)


def _broker(tmp_path, book):
    d = tmp_path / "paper"
    d.mkdir(parents=True, exist_ok=True)
    return FMPPaperBroker(db_url="sqlite:///" + str(d / "paper.db"), quote_book=book)


def _intent(**kw):
    d = dict(strategy_id="s", symbol="AAA", side=OrderSide.BUY, qty=10.0,
             order_type=OrderType.LIMIT, limit_price=101.5, client_order_id="b1", session="post")
    d.update(kw)
    return OrderIntent(**d)


def test_broker_exit_fills_across_a_wide_spread_but_an_entry_does_not(tmp_path, _post_clock):
    fresh = {"q": _row(99.95, 100.05)}  # 10 bps: lets the entry fill first
    b = _book(lambda s: fresh["q"], max_age_seconds=300)
    broker = _broker(tmp_path, b)
    assert asyncio.run(broker.submit_order(_intent())).status == OrderStatus.FILLED

    wide = _book(lambda s: _row(*WIDE_200))
    broker._quote_book = wide
    # A second BUY (an add, not reducing) against the 200 bps quote: rejected.
    add = asyncio.run(broker.submit_order(_intent(client_order_id="b2", limit_price=102.0)))
    assert add.status == OrderStatus.REJECTED
    assert add.quote_context["reject_reason"] == eq.EXT_SPREAD_TOO_WIDE
    # The SELL reduces the held long: it may cross the wider spread, at the bid.
    sell = asyncio.run(broker.submit_order(_intent(
        client_order_id="s1", side=OrderSide.SELL, qty=10.0, limit_price=98.5)))
    assert sell.status == OrderStatus.FILLED
    assert sell.filled_avg_price == 99.0
    assert sell.quote_context.get("exit_spread_cap") is True


def test_broker_exit_beyond_the_exit_cap_is_rejected(tmp_path, _post_clock):
    b = _book(lambda s: _row(99.95, 100.05))
    broker = _broker(tmp_path, b)
    assert asyncio.run(broker.submit_order(_intent())).status == OrderStatus.FILLED
    broker._quote_book = _book(lambda s: _row(97.0, 103.0))  # ~600 bps
    sell = asyncio.run(broker.submit_order(_intent(
        client_order_id="s1", side=OrderSide.SELL, qty=10.0, limit_price=96.0)))
    assert sell.status == OrderStatus.REJECTED
    assert sell.quote_context["reject_reason"] == eq.EXT_SPREAD_TOO_WIDE


def test_broker_sell_that_would_flip_short_keeps_the_entry_cap(tmp_path, _post_clock):
    b = _book(lambda s: _row(99.95, 100.05))
    broker = _broker(tmp_path, b)
    assert asyncio.run(broker.submit_order(_intent())).status == OrderStatus.FILLED
    broker._quote_book = _book(lambda s: _row(*WIDE_200))
    sell = asyncio.run(broker.submit_order(_intent(
        client_order_id="s1", side=OrderSide.SELL, qty=25.0, limit_price=98.5)))
    assert sell.status == OrderStatus.REJECTED
    assert sell.quote_context["reject_reason"] == eq.EXT_SPREAD_TOO_WIDE


# ---------------------------------------------------------------- shadow: main's sent bids
def test_shadow_main_quotes_read_a_bid_main_sent_at_submission():
    from execution.rule_shadow import _MainDecisionQuotes

    class Book:
        def peek(self, sym, *, not_before=None, exit=False):
            return None, ("exit" if exit else "entry")

    main = {"session": "post", "bids": {"A": 10.0},
            "reasons": {"A": None, "B": eq.EXT_STALE_QUOTE, "C": eq.EXT_STALE_QUOTE},
            "not_sent": {"C": eq.EXT_STALE_QUOTE}, "sent_bids": {"B": 20.0, "C": 30.0}}
    src = _MainDecisionQuotes(main, Book())
    assert src.peek("A")[0].bid == 10.0
    assert src.peek("B")[0].bid == 20.0  # stop sent with its submission bid
    assert src.peek("C") == (None, eq.EXT_STALE_QUOTE)  # not sent wins
    assert src.peek("Z", exit=True) == (None, "exit")  # non-held: the book, exit-aware
    assert src.peek("Z") == (None, "entry")
    assert src.get("B", exit=True)[0].bid == 20.0


# ---------------------------------------------------------------- refresh rules (review fixes)
def test_a_quote_usable_only_for_exits_is_refreshed_when_it_ages_out():
    now = [NOW]
    n = {"i": 0}

    def payload(sym):
        n["i"] += 1
        return _row(*WIDE_200, age_s=10) if n["i"] == 1 else _row(99.5, 100.5, age_s=0)

    b = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75, max_exit_spread_bps=300,
                          fetch=payload, clock=lambda: now[0])
    assert b.get("AAA", not_before=POST_START, exit=True)[1] is None
    now[0] = NOW + timedelta(seconds=400)  # the 200 bps quote ages out
    q, why = b.get("AAA", not_before=POST_START, exit=True)
    assert n["i"] == 2, "an exit-usable quote is refreshed like an entry-usable one"


def test_force_refresh_is_once_per_symbol_per_book():
    calls = []

    def fetch(sym):
        calls.append(sym)
        return _row(50.0, 50.2, age_s=30 * 60)

    b = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75, fetch=fetch, clock=lambda: NOW)
    assert b.get("AAA", not_before=POST_START)[1] == eq.EXT_STALE_QUOTE
    assert b.get("AAA", not_before=POST_START)[1] == eq.EXT_STALE_QUOTE
    assert calls == ["AAA"], "the normal rules never refetch an already-stale print"
    assert b.get("AAA", not_before=POST_START, force_refresh=True)[1] == eq.EXT_STALE_QUOTE
    assert b.get("AAA", not_before=POST_START, force_refresh=True)[1] == eq.EXT_STALE_QUOTE
    assert calls == ["AAA", "AAA"]


def test_fresh_exit_limit_force_refresh_reads_the_current_print():
    prints = iter([_row(50.0, 50.2, age_s=30 * 60), _row(49.0, 49.1, age_s=2)])
    b = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75,
                          fetch=lambda s: next(prints), clock=lambda: NOW)
    b.prefetch(["AAA"], deadline_seconds=5, not_before=POST_START)
    assert eq.fresh_exit_limit(b, "AAA", not_before=POST_START, wait_seconds=None)[2] == eq.EXT_STALE_QUOTE
    lim, touch, why = eq.fresh_exit_limit(b, "AAA", not_before=POST_START, wait_seconds=None,
                                          force_refresh=True)
    assert why is None and touch == 49.0


def test_stop_exit_context_records_the_stop_check_quote():
    import json as _json
    from execution.trade_context import build_stop_exit_context

    q = {"bid": 95.0, "ask": 95.1, "quote_ts": "2026-11-30T21:30:00+00:00", "spread_bps": 10.5,
         "bid_size": 1}
    ctx = build_stop_exit_context({"Symbol": "A"}, held_qty=1, entry_price=100, atr=2,
                                  atr_source="entry", multiple=2, stop_level=96,
                                  price_at_decision=95, stop_check_quote=q)
    body = _json.loads(ctx["exit_context_json"])
    assert body["price_source"] == "ext_stop_check_bid"
    assert body["stop_check_quote"] == {"bid": 95.0, "ask": 95.1,
                                        "quote_ts": "2026-11-30T21:30:00+00:00", "spread_bps": 10.5}
    plain = _json.loads(build_stop_exit_context({"Symbol": "A"}, held_qty=1, entry_price=100, atr=2,
                                                atr_source="entry", multiple=2, stop_level=96,
                                                price_at_decision=95)["exit_context_json"])
    assert "price_source" not in plain and "stop_check_quote" not in plain


# ---------------------------------------------------------------- old-quote stop exits (operator 2026-11-25)
def _held_broker(tmp_path):
    """A broker holding 10 AAA bought on a fresh quote; returns it."""
    broker = _broker(tmp_path, _book(lambda s: _row(99.95, 100.05)))
    assert asyncio.run(broker.submit_order(_intent())).status == OrderStatus.FILLED
    return broker


def test_peek_stop_exit_uses_the_stop_check_age_and_the_exit_spread():
    b = _book(_row(50.0, 50.2, age_s=30 * 60))
    b.prefetch(["AAA"], deadline_seconds=5, not_before=POST_START)
    q, why = b.peek_stop_exit("AAA", not_before=POST_START)
    assert why is None and q.bid == 50.0
    wide = _book(_row(98.0, 102.0, age_s=30 * 60))  # 400 bps: fine for detection, not a fill
    wide.prefetch(["AAA"], deadline_seconds=5, not_before=POST_START)
    assert wide.peek_stop_check("AAA", not_before=POST_START)[1] is None
    assert wide.peek_stop_exit("AAA", not_before=POST_START) == (None, eq.EXT_SPREAD_TOO_WIDE)
    old = _book(_row(50.0, 50.2, age_s=3 * 3600))
    old.prefetch(["AAA"], deadline_seconds=5, not_before=POST_START - timedelta(hours=4))
    assert old.peek_stop_exit("AAA", not_before=POST_START - timedelta(hours=4))[1] == eq.EXT_STALE_QUOTE


def test_fresh_exit_limit_old_quote_ok_falls_back_to_the_standing_quote():
    b = _book(_row(50.0, 50.2, age_s=30 * 60))
    b.prefetch(["AAA"], deadline_seconds=5, not_before=POST_START)
    assert eq.fresh_exit_limit(b, "AAA", not_before=POST_START, wait_seconds=None,
                               force_refresh=True)[2] == eq.EXT_STALE_QUOTE
    lim, touch, why = eq.fresh_exit_limit(b, "AAA", not_before=POST_START, wait_seconds=None,
                                          force_refresh=True, old_quote_ok=True)
    assert why is None and touch == 50.0 and lim < 50.0


@pytest.mark.parametrize("flag,enabled,qty,filled", [
    (True, True, 10.0, True),     # a flagged stop that reduces the long: fills on the old quote
    (False, True, 10.0, False),   # not flagged (entry, signal exit): the 300 s age still applies
    (True, False, 10.0, False),   # setting off
    (True, True, 25.0, False),    # would flip short: not reducing
])
def test_broker_old_quote_stop_exit(tmp_path, monkeypatch, _post_clock, flag, enabled, qty, filled):
    monkeypatch.setattr(settings, "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED", enabled)
    broker = _held_broker(tmp_path)
    old = _book(lambda s: _row(99.0, 99.4, age_s=30 * 60))  # 40 bps, 30 min old
    broker._quote_book = old
    intent = _intent(client_order_id="s1", side=OrderSide.SELL, qty=qty, limit_price=98.5)
    intent.ext_old_quote_exit = flag
    r = asyncio.run(broker.submit_order(intent))
    if filled:
        assert r.status == OrderStatus.FILLED and r.filled_avg_price == 99.0
        assert r.quote_context.get("old_quote_exit") is True
        assert r.quote_context["quote_age_s"] == pytest.approx(30 * 60, abs=5)
    else:
        assert r.status == OrderStatus.REJECTED
        assert r.quote_context["reject_reason"] == eq.EXT_STALE_QUOTE



def test_broker_flagged_buy_never_fills_on_the_old_quote(tmp_path, monkeypatch, _post_clock):
    # The flag alone is not enough: an entry reduces nothing, so it keeps the 300 s age.
    monkeypatch.setattr(settings, "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED", True)
    broker = _broker(tmp_path, _book(lambda s: _row(99.0, 99.4, age_s=30 * 60)))
    intent = _intent(client_order_id="b1", limit_price=100.0)
    intent.ext_old_quote_exit = True
    r = asyncio.run(broker.submit_order(intent))
    assert r.status == OrderStatus.REJECTED
    assert r.quote_context["reject_reason"] == eq.EXT_STALE_QUOTE
    assert "old_quote_exit" not in r.quote_context


def test_broker_old_quote_stop_refused_past_the_exit_spread_cap(tmp_path, monkeypatch, _post_clock):
    monkeypatch.setattr(settings, "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED", True)
    broker = _held_broker(tmp_path)
    broker._quote_book = _book(lambda s: _row(98.0, 102.0, age_s=30 * 60))  # 400 bps > 300
    intent = _intent(client_order_id="s2", side=OrderSide.SELL, qty=10.0, limit_price=97.0)
    intent.ext_old_quote_exit = True
    r = asyncio.run(broker.submit_order(intent))
    assert r.status == OrderStatus.REJECTED
    assert "old_quote_exit" not in r.quote_context

def test_old_quote_exit_setting_ships_on():
    from settings import Settings
    from shared.env_io import ALLOWED_KEYS

    assert Settings.model_fields["PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED"].default is True
    assert "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED" in ALLOWED_KEYS


# ------------------------------------------- review A: one answer per cycle whoever spent the forced refresh
def test_old_quote_fallback_is_the_same_after_a_failed_forced_refresh():
    calls = []

    def fetch(sym):
        calls.append(sym)
        if len(calls) == 1:
            return _row(95.0, 95.05, age_s=30 * 60)
        raise RuntimeError("transport blip")

    b = ExtendedQuoteBook(fetch=fetch, clock=lambda: NOW, max_age_seconds=300, max_spread_bps=75,
                          max_exit_spread_bps=300, stop_check_max_age_seconds=7200,
                          stop_check_max_spread_bps=500)
    b.prefetch(["AAA"], deadline_seconds=5, not_before=POST_START)
    first = eq.fresh_exit_limit(b, "AAA", not_before=POST_START, wait_seconds=None,
                                force_refresh=True, old_quote_ok=True)
    second = eq.fresh_exit_limit(b, "AAA", not_before=POST_START, wait_seconds=None,
                                 force_refresh=True, old_quote_ok=True)
    assert first == second and first[1] == 95.0 and first[2] is None
    assert len(calls) == 2  # the prefetch, then the one (failed) forced refresh


def test_broker_old_quote_stop_after_a_failed_refetch(tmp_path, monkeypatch, _post_clock):
    monkeypatch.setattr(settings, "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED", True)
    broker = _held_broker(tmp_path)
    book = _book(lambda s: _row(99.0, 99.4, age_s=30 * 60))
    book.prefetch(["AAA"], deadline_seconds=5, not_before=POST_START)
    monkeypatch.setattr(book, "get", lambda *a, **k: (None, eq.EXT_FETCH_FAILED))
    broker._quote_book = book
    intent = _intent(client_order_id="s3", side=OrderSide.SELL, qty=10.0, limit_price=98.5)
    intent.ext_old_quote_exit = True
    r = asyncio.run(broker.submit_order(intent))
    assert r.status == OrderStatus.FILLED and r.filled_avg_price == 99.0
    assert r.quote_context.get("old_quote_exit") is True


# ------------------------------------------- review A: shadow legs get old-quote stops, as live
class _ShadowStore:
    def __init__(self, legs):
        import pandas as pd
        self.legs = pd.DataFrame(legs)
        self.closed: list = []

    def open_legs_frame(self, strict=False):
        return self.legs.copy()

    def close_leg(self, leg_id, **kw):
        self.closed.append((leg_id, kw))
        return True

    def mark_seen(self, ids, price=None, seen_at=None):
        return len(ids)

    def bump_missing(self, ids, **kw):
        return {"bumped": len(ids), "row_lost": 0}

    def read_ledger_window(self, *a, **k):
        import pandas as pd
        return pd.DataFrame()


class _ShadowPaper:
    def open_positions_by_strategy(self, ids):
        return {}

    def open_position_entry_ts_by_strategy(self, ids):
        return {}

    def open_position_entry_indicators(self, sid):
        return {}


def _shadow_leg(i, sym, mult):
    return {"id": i, "study_id": "s2_test", "arm": "A", "symbol": sym,
            "source_entry_ts": datetime(2026, 11, 20, 15, 0), "source_entry_price": 100.0,
            "qty": 1.0, "market_cap": 5e10, "atr_multiple": mult, "entry_atr": 1.0}


def _run_shadow(monkeypatch, legs, signal, *, main=None, enabled=True):
    import pandas as pd
    from types import SimpleNamespace
    import execution.rule_shadow as rs

    monkeypatch.setattr("execution.rule_studies.pause_reason", lambda *a, **k: None)
    monkeypatch.setattr(settings, "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED", enabled)
    study = SimpleNamespace(study_id="s2_test", arm_ids=("A",), arms={"A": 2.0}, kind="exit",
                            start_date=datetime(2026, 1, 1).date())
    store = _ShadowStore(legs)
    dash = pd.DataFrame([{"Symbol": "AAA", "Action Signal": signal, "Price": 99.5, "ATR": 1.0}])
    book = _book(lambda s: _row(97.0, 97.2, age_s=30 * 60))  # 30 min old, 20 bps
    out = rs.run_rule_shadow(dashboard_df=dash, store=store, paper_store=_ShadowPaper(), now=NOW,
                             may_persist=lambda: True, market_open=False, studies=[study],
                             paper_session="post", quote_book=book, main_ext_quotes=main)
    return out, store


def test_shadow_leg_stop_fires_on_the_standing_quote(monkeypatch):
    # Tight leg (stop 98) fires at the standing bid 97; loose leg (stop 96) holds.
    out, store = _run_shadow(monkeypatch, [_shadow_leg(1, "AAA", 2.0), _shadow_leg(2, "AAA", 4.0)],
                             "HOLD")
    assert [c[0] for c in store.closed] == [1]
    assert store.closed[0][1]["exit_price"] == pytest.approx(97.0)
    assert store.closed[0][1]["close_reason"] == "stop_atr"
    assert out["ext_unpriced"] == ["AAA"] and out["ext_old_quote_stops"] == [1]


@pytest.mark.parametrize("signal,enabled,main", [
    ("SELL", True, None),    # a signal exit never closes on the standing quote
    ("HOLD", False, None),   # setting off
    ("HOLD", True, {"session": "post", "reasons": {"AAA": eq.EXT_STALE_QUOTE}, "bids": {},
                    "not_sent": {"AAA": eq.EXT_STALE_QUOTE}, "sent_bids": {}}),  # main held it
])
def test_shadow_leg_holds_without_an_old_quote_stop(monkeypatch, signal, enabled, main):
    out, store = _run_shadow(monkeypatch, [_shadow_leg(1, "AAA", 2.0)], signal,
                             main=main, enabled=enabled)
    assert store.closed == []
    assert "ext_old_quote_stops" not in out
