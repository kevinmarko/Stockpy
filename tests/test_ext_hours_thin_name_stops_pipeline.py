"""Extended-hours ATR stops on thin names: the pipeline and rule-arm wiring.

A held name with no FILL-usable aftermarket bid (quote older than
PAPER_EXT_MAX_QUOTE_AGE_SECONDS, or spread over the exit cap) used to get
Price = NaN, so its ATR stop was never evaluated (``price_unavailable``). Now
the stop is judged on the book's detection-only stop-check bid
(``Price_Stop_Check``) and SENT only with a fill-usable bid from
``fresh_exit_limit`` at submission; else it is logged not-sent.

Offline: main_orchestrator._execute_broker_orders over
tests/test_execute_broker_orders.py's MockBroker (it records intents, it does
not fill: the broker's fill at the bid is pinned in
tests/test_ext_hours_thin_name_stops.py), a real ExtendedQuoteBook over an
injected fetch and clock, frozen inside the 2026-10-05 post session. The
rule-arm sleeves use tests/test_rule_arm_sleeves.py's ledger fake. The book-
level rules (exit cap, peek_stop_check, ext_price_rows columns) are in
tests/test_ext_hours_thin_name_stops.py.
"""
from __future__ import annotations

import math
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

import main_orchestrator
from execution import extended_quotes as eq
from execution.broker_base import OrderSide, OrderType
from execution.extended_quotes import ExtendedQuoteBook
from settings import settings
from tests.test_execute_broker_orders import MockBroker, _df, _tagged_pos
from tests.test_execute_broker_orders_extended import _install, _run

# 2026-10-05 is a Monday: 21:00 UTC = 17:00 ET (post); the post session
# opened at 16:00 ET = 20:00 UTC.
POST_NOW = datetime(2026, 10, 5, 21, 0, 0, tzinfo=timezone.utc)
POST_START = datetime(2026, 10, 5, 20, 0, 0, tzinfo=timezone.utc)
REGULAR_NOW = datetime(2026, 10, 5, 15, 0, 0, tzinfo=timezone.utc)
PID = main_orchestrator.PIPELINE_STRATEGY_ID
EXIT_BUF = 50.0  # PAPER_EXT_EXIT_LIMIT_BUFFER_BPS, pinned below

# _tagged_pos enters at 100; ATR 2 x multiple 2 -> stop level 96.
STOP_LEVEL = 96.0


def _quote(bid: float, ask: float, ts: datetime, size: float = 100.0) -> list:
    """One /aftermarket-quote payload printed at ``ts``."""
    return [{"symbol": "X", "bidPrice": bid, "askPrice": ask, "bidSize": size,
             "askSize": size, "timestamp": int(ts.timestamp() * 1000)}]


def _ask_for_spread(bid: float, bps: float) -> float:
    """The ask that puts (ask - bid) / mid at ``bps``."""
    k = bps / 1e4
    return bid * (2 + k) / (2 - k)


def _book(quotes: dict[str, Any], clock, **kw) -> ExtendedQuoteBook:
    """A real book: fill caps 300 s / 75 bps, exit cap 300 bps, stop check
    7200 s / 500 bps (the shipped defaults, passed explicitly). ``quotes``
    values are payloads, exceptions, or callables (call number -> payload)."""
    calls: list = []

    def fetch(sym: str):
        calls.append(sym)
        q = quotes.get(sym)
        if callable(q):
            q = q(calls.count(sym))
        if isinstance(q, Exception):
            raise q
        return q if q is not None else []

    caps = {"max_age_seconds": 300, "max_spread_bps": 75, "max_exit_spread_bps": 300,
            "stop_check_max_age_seconds": 7200, "stop_check_max_spread_bps": 500}
    caps.update(kw)
    book = ExtendedQuoteBook(fetch=fetch, clock=clock, **caps)
    book.calls = calls  # type: ignore[attr-defined]
    return book


def _stop_env(monkeypatch, *, now=POST_NOW, positions=None):
    broker = MockBroker(positions=positions or [_tagged_pos("SPY", 2.0, PID)], equity=100_000.0)
    _ctor, telemetry_mock = _install(monkeypatch, broker=broker, now=now)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 2.0, raising=False)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS", 0, raising=False)
    monkeypatch.setattr(settings, "PAPER_EXT_EXIT_LIMIT_BUFFER_BPS", EXIT_BUF, raising=False)
    return broker, telemetry_mock


def _hold_df(price: float = 99.0, **extra):
    # Dashboard close 99 is above the stop: only the aftermarket bid can trip it.
    return _df([{"Symbol": "SPY", "Action Signal": "HOLD", "Kelly Target": 0.0, "Price": price,
                 "ATR": 2.0, **extra}])


def _lines(mock_method) -> list:
    out = []
    for c in mock_method.call_args_list:
        if not c.args:
            continue
        try:
            out.append(str(c.args[0]) % c.args[1:])
        except (TypeError, ValueError):
            out.append(str(c.args[0]))
    return out


def _not_evaluated(telemetry_mock, sym="SPY") -> list:
    return [s for s in _lines(telemetry_mock.warning) if s.startswith(f"ATR stop not evaluated for {sym}")]


def _stop_check_lines(telemetry_mock) -> list:
    return [s for s in _lines(telemetry_mock.info) if "judged on a stop-check bid" in s]


# ---------------------------------------------------------------------------
# A. Detected on the stop-check bid, not sent without a fill-usable bid
# ---------------------------------------------------------------------------

def test_stale_quote_below_the_stop_fills_on_the_standing_quote(monkeypatch):
    """Operator 2026-11-25 ("Allow old-quote exits"): a 30-min-old print with
    bid 95 <= stop 96 triggers the stop; the forced refresh returns the same
    print, so the stop is sent on that standing quote (LIMIT below the bid,
    flagged for the broker's old-quote fill)."""
    broker, telemetry_mock = _stop_env(monkeypatch)
    monkeypatch.setattr(settings, "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED", True, raising=False)
    book = _book({"SPY": _quote(95.0, 95.05, POST_NOW - timedelta(minutes=30))}, lambda: POST_NOW)
    out: dict = {}
    _run(_hold_df(), session="post", book=book, ext_quotes_out=out)

    (intent,) = [i for i in broker.submitted if i.symbol == "SPY"]
    assert intent.side == OrderSide.SELL and intent.order_type == OrderType.LIMIT
    assert intent.limit_price == pytest.approx(95.0 * (1 - EXIT_BUF / 1e4))
    assert intent.ext_old_quote_exit is True
    assert _not_evaluated(telemetry_mock) == []
    (line,) = _stop_check_lines(telemetry_mock)
    assert "1 names, 1 triggered ['SPY']" in line
    assert out["sent_bids"] == {"SPY": 95.0} and out["not_sent"] == {}
    assert book.calls == ["SPY", "SPY"]  # the prefetch, then the one forced refresh


def test_stale_quote_stop_is_not_sent_with_old_quote_exits_off(monkeypatch):
    """PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED off: the stop is detected and
    logged, but nothing is sent without a fill-usable bid."""
    broker, telemetry_mock = _stop_env(monkeypatch)
    monkeypatch.setattr(settings, "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED", False, raising=False)
    book = _book({"SPY": _quote(95.0, 95.05, POST_NOW - timedelta(minutes=30))}, lambda: POST_NOW)
    out: dict = {}
    _run(_hold_df(), session="post", book=book, ext_quotes_out=out)

    assert broker.submitted == []
    infos = _lines(telemetry_mock.info)
    assert any(s.startswith("Exit SPY not sent this post-market cycle") and "ext_stale_quote" in s
               for s in infos)
    assert out["not_sent"] == {"SPY": eq.EXT_STALE_QUOTE}
    assert out["sent_bids"] == {}


def test_signal_exit_never_uses_the_standing_quote(monkeypatch):
    """Only a triggered ATR stop may fill on an old quote: a SELL signal on a
    stale name is still not sent."""
    broker, telemetry_mock = _stop_env(monkeypatch)
    monkeypatch.setattr(settings, "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED", True, raising=False)
    book = _book({"SPY": _quote(98.0, 98.05, POST_NOW - timedelta(minutes=30))}, lambda: POST_NOW)
    df = _df([{"Symbol": "SPY", "Action Signal": "SELL", "Kelly Target": 0.0, "Price": 99.0,
               "ATR": 2.0}])
    _run(df, session="post", book=book, ext_quotes_out={})
    assert [i for i in broker.submitted if i.symbol == "SPY"] == []


def test_forced_refresh_at_submission_sends_a_stop_judged_on_a_stale_bid(monkeypatch):
    """The prefetch serves a 30-min-old print (stop-check bid 95 <= 96); the
    forced refresh at submission returns a fresh print below the stop: the
    stop is sent off that fresh bid and the shadow hand-off records it."""
    broker, telemetry_mock = _stop_env(monkeypatch)
    payloads = {1: _quote(95.0, 95.05, POST_NOW - timedelta(minutes=30)),
                2: _quote(94.5, 94.6, POST_NOW - timedelta(seconds=5))}
    book = _book({"SPY": lambda n: payloads.get(n, payloads[2])}, lambda: POST_NOW)
    out: dict = {}
    _run(_hold_df(), session="post", book=book, ext_quotes_out=out)

    (intent,) = [i for i in broker.submitted if i.symbol == "SPY"]
    assert intent.side == OrderSide.SELL and intent.order_type == OrderType.LIMIT
    assert intent.limit_price == pytest.approx(94.5 * (1 - EXIT_BUF / 1e4))
    assert book.calls == ["SPY", "SPY"]
    assert out["sent_bids"] == {"SPY": 94.5}
    ctx = json.loads(intent.decision_context["exit_context_json"])
    assert ctx["price_source"] == "ext_stop_check_bid"
    assert ctx["stop_check_quote"]["bid"] == 95.0


def test_stop_judged_on_a_stale_bid_is_not_sent_when_the_fresh_bid_recovered(monkeypatch):
    """Stop-check bid 95 <= 96 triggers, but the forced refresh shows a fresh
    bid of 97 (above the stop): not confirmed, nothing sent, the shadow sees
    it as not sent."""
    broker, telemetry_mock = _stop_env(monkeypatch)
    payloads = {1: _quote(95.0, 95.05, POST_NOW - timedelta(minutes=30)),
                2: _quote(97.0, 97.05, POST_NOW - timedelta(seconds=5))}
    book = _book({"SPY": lambda n: payloads.get(n, payloads[2])}, lambda: POST_NOW)
    out: dict = {}
    _run(_hold_df(), session="post", book=book, ext_quotes_out=out)

    assert broker.submitted == []
    assert out["not_sent"] == {"SPY": "stop_not_confirmed"}
    assert out["sent_bids"] == {}
    assert any("not confirmed" in s and "97.0000" in s for s in _lines(telemetry_mock.info))


def test_fresh_quote_wider_than_the_exit_cap_is_detected_but_not_sent(monkeypatch):
    """Fresh, 400 bps wide: over the 300 bps exit cap (no fill), inside the
    500 bps stop-check cap (detection)."""
    broker, telemetry_mock = _stop_env(monkeypatch)
    book = _book({"SPY": _quote(95.0, _ask_for_spread(95.0, 400), POST_NOW - timedelta(seconds=20))},
                 lambda: POST_NOW)
    out: dict = {}
    _run(_hold_df(), session="post", book=book, ext_quotes_out=out)

    assert broker.submitted == []
    assert _not_evaluated(telemetry_mock) == []
    (line,) = _stop_check_lines(telemetry_mock)
    assert "1 triggered ['SPY']" in line
    assert out["not_sent"] == {"SPY": eq.EXT_SPREAD_TOO_WIDE}
    assert out["sent_bids"] == {}


# ---------------------------------------------------------------------------
# B. Sent as a LIMIT when a fill-usable bid exists
# ---------------------------------------------------------------------------

def test_fresh_quote_200bps_wide_is_an_exit_fill_and_the_stop_is_sent(monkeypatch):
    """200 bps: blocked at 75 for entries, inside the 300 bps exit cap, so the
    held name's Price IS the bid (no stop-check fallback needed)."""
    broker, telemetry_mock = _stop_env(monkeypatch)
    ask = _ask_for_spread(95.0, 200)
    book = _book({"SPY": _quote(95.0, ask, POST_NOW - timedelta(seconds=20))}, lambda: POST_NOW)
    out: dict = {}
    _run(_hold_df(), session="post", book=book, ext_quotes_out=out)

    (sell,) = broker.submitted
    assert sell.side is OrderSide.SELL and sell.qty == pytest.approx(2.0)
    assert sell.order_type is OrderType.LIMIT and sell.session == "post"
    assert sell.limit_price == pytest.approx(95.0 * (1 - EXIT_BUF / 1e4), abs=1e-9)
    assert sell.decision_context.get("close_reason") == "stop_atr"
    assert out["bids"] == {"SPY": pytest.approx(95.0, abs=1e-9)}
    assert out["not_sent"] == {} and out["sent_bids"] == {}, "a prefetched fill bid: not a submission bid"
    assert _stop_check_lines(telemetry_mock) == [], "Price was fill-usable: no stop-check fallback"
    # The same quote is still refused to an entry (75 bps).
    assert book.peek("SPY", not_before=POST_START) == (None, eq.EXT_SPREAD_TOO_WIDE)


def test_stop_judged_on_stop_check_bid_is_sent_off_a_fresh_submission_bid(monkeypatch):
    """The reachable stale-then-fresh path with a real book: the memo holds a
    print that was usable when fetched but has aged past 300 s; the prefetch's
    age-out refresh fails in transit, so the stop is judged on the stop-check
    bid (95.5); 90 s later the submission refresh returns a fresh print (95.2)
    and the stop goes out off it, recorded in ``sent_bids``."""
    broker, telemetry_mock = _stop_env(monkeypatch)
    clock = {"now": POST_NOW - timedelta(seconds=400)}
    first_print = clock["now"] - timedelta(seconds=20)

    def _spy(n):
        if n == 1:
            return _quote(95.5, 95.55, first_print)
        if n == 2:
            return ConnectionError("blip")
        return _quote(95.2, 95.25, clock["now"] - timedelta(seconds=10))

    book = _book({"SPY": _spy}, lambda: clock["now"])
    # An earlier consumer of the cycle's shared book fetched it while fresh.
    q, why = book.get("SPY", not_before=POST_START)
    assert why is None and q.bid == pytest.approx(95.5)
    clock["now"] = POST_NOW
    orig = eq.fresh_exit_limit

    def _later(*a, **k):
        clock["now"] = POST_NOW + timedelta(seconds=90)  # past the 60 s refetch gap
        return orig(*a, **k)

    monkeypatch.setattr(eq, "fresh_exit_limit", _later)
    out: dict = {}
    _run(_hold_df(), session="post", book=book, ext_quotes_out=out)

    assert book.calls == ["SPY", "SPY", "SPY"], "seed, failed prefetch refresh, submission refresh"
    assert _not_evaluated(telemetry_mock) == []
    (line,) = _stop_check_lines(telemetry_mock)
    assert "1 triggered ['SPY']" in line
    (sell,) = broker.submitted
    assert sell.order_type is OrderType.LIMIT and sell.session == "post"
    assert sell.limit_price == pytest.approx(95.2 * (1 - EXIT_BUF / 1e4), abs=1e-9)
    assert sell.decision_context.get("close_reason") == "stop_atr"
    assert out["bids"] == {} and out["reasons"] == {"SPY": eq.EXT_STALE_QUOTE}
    assert out["sent_bids"] == {"SPY": pytest.approx(95.2, abs=1e-9)}
    assert out["not_sent"] == {}


# ---------------------------------------------------------------------------
# C. A stop-check bid above the stop: no stop
# ---------------------------------------------------------------------------

def test_stale_quote_above_the_stop_triggers_nothing(monkeypatch):
    broker, telemetry_mock = _stop_env(monkeypatch)
    book = _book({"SPY": _quote(97.0, 97.05, POST_NOW - timedelta(minutes=30))}, lambda: POST_NOW)
    out: dict = {}
    _run(_hold_df(price=95.0), session="post", book=book, ext_quotes_out=out)

    assert broker.submitted == [], "neither the stop-check bid nor the stale close trips it"
    assert _not_evaluated(telemetry_mock) == []
    (line,) = _stop_check_lines(telemetry_mock)
    assert "1 names, 0 triggered []" in line
    assert out["not_sent"] == {} and out["sent_bids"] == {}


# ---------------------------------------------------------------------------
# D. Outside the stop-check rules: still price_unavailable
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("payload", [
    # Printed 15:50 ET, before the post session opened (inside 7200 s).
    _quote(95.0, 95.05, POST_START - timedelta(minutes=10)),
    # Fresh but ~612 bps wide: over the 500 bps stop-check cap.
    _quote(95.0, 101.0, POST_NOW - timedelta(seconds=20)),
    # Older than the 7200 s stop-check age.
    _quote(95.0, 95.05, POST_NOW - timedelta(seconds=7300)),
], ids=["before_session_start", "spread_over_stop_check_cap", "older_than_stop_check_age"])
def test_quote_outside_the_stop_check_rules_is_not_evaluated(monkeypatch, payload):
    broker, telemetry_mock = _stop_env(monkeypatch)
    book = _book({"SPY": payload}, lambda: POST_NOW)
    out: dict = {}
    _run(_hold_df(), session="post", book=book, ext_quotes_out=out)

    assert broker.submitted == []
    assert _not_evaluated(telemetry_mock) == ["ATR stop not evaluated for SPY: price_unavailable"]
    assert _stop_check_lines(telemetry_mock) == []
    assert out["not_sent"] == {}


def test_stop_check_caps_equal_to_fill_caps_restore_the_old_skip(monkeypatch):
    """With the stop-check age at the fill age the 30-min print detects
    nothing: the stop is skipped exactly as before the change."""
    broker, telemetry_mock = _stop_env(monkeypatch)
    book = _book({"SPY": _quote(95.0, 95.05, POST_NOW - timedelta(minutes=30))}, lambda: POST_NOW,
                 stop_check_max_age_seconds=300)
    _run(_hold_df(), session="post", book=book)
    assert broker.submitted == []
    assert _not_evaluated(telemetry_mock) == ["ATR stop not evaluated for SPY: price_unavailable"]


# ---------------------------------------------------------------------------
# E. Regular session: unchanged, Price_Stop_Check never read
# ---------------------------------------------------------------------------

def test_regular_session_stop_is_a_market_order_on_the_row_price(monkeypatch):
    broker, telemetry_mock = _stop_env(monkeypatch, now=REGULAR_NOW)
    out: dict = {}
    _run(_hold_df(price=95.0), session="regular", book=None, ext_quotes_out=out)
    (sell,) = broker.submitted
    assert sell.order_type is OrderType.MARKET and sell.limit_price is None
    assert sell.session == "regular"
    assert sell.decision_context.get("close_reason") == "stop_atr"
    assert out == {}
    assert _stop_check_lines(telemetry_mock) == []


def test_regular_session_ignores_a_stray_price_stop_check(monkeypatch):
    """A NaN Price is not filled in from Price_Stop_Check outside an extended
    session: the stop stays price_unavailable."""
    broker, telemetry_mock = _stop_env(monkeypatch, now=REGULAR_NOW)
    _run(_hold_df(price=float("nan"), Price_Stop_Check=90.0), session="regular", book=None)
    assert broker.submitted == []
    assert _not_evaluated(telemetry_mock) == ["ATR stop not evaluated for SPY: price_unavailable"]
    assert _stop_check_lines(telemetry_mock) == []


# ---------------------------------------------------------------------------
# F. rule_arm_sleeves._exit_for on the stop-check bid
# ---------------------------------------------------------------------------

def _pos(sym="BBB", qty=10.0, entry=100.0):
    return SimpleNamespace(symbol=sym, qty=qty, avg_entry_price=entry)


def _sleeve_row(price, stop_check=None, *, atr=1.0, signal="HOLD"):
    row = {"Symbol": "BBB", "Action Signal": signal, "ATR": atr, "Price": price}
    if stop_check is not None:
        row["Price_Stop_Check"] = stop_check
    return row


# Entry 100, ATR 1, multiple 2.5 -> stop level 97.5.
@pytest.mark.parametrize("price", [float("nan"), None, "n/a"])
def test_exit_for_uses_the_stop_check_bid_without_a_fill_price(price):
    from execution import rule_arm_sleeves as ras

    ex, why = ras._exit_for(_pos(), _sleeve_row(price, 97.0), 2.5, None)
    assert why == "triggered"
    assert ex["close_reason"] == ras.STOP_ATR_CLOSE_REASON
    assert ex["detail"].startswith("price 97 <= stop 97.5")


def test_exit_for_without_either_price_holds_price_unavailable():
    from execution import rule_arm_sleeves as ras
    from execution.paper_entry_rules import STOP_SKIP_PRICE_UNAVAILABLE

    assert ras._exit_for(_pos(), _sleeve_row(float("nan"), float("nan")), 2.5, None) == (
        None, STOP_SKIP_PRICE_UNAVAILABLE)
    assert ras._exit_for(_pos(), _sleeve_row(float("nan")), 2.5, None) == (
        None, STOP_SKIP_PRICE_UNAVAILABLE)


def test_exit_for_with_a_fill_price_ignores_the_stop_check_bid():
    from execution import rule_arm_sleeves as ras
    from execution.paper_entry_rules import STOP_SKIP_NOT_TRIGGERED

    # A finite fill bid above the stop wins over a lower stop-check bid ...
    assert ras._exit_for(_pos(), _sleeve_row(99.0, 90.0), 2.5, None) == (None, STOP_SKIP_NOT_TRIGGERED)
    # ... and a finite fill bid below it triggers on itself, not the stop-check bid.
    ex, why = ras._exit_for(_pos(), _sleeve_row(97.0, 99.0), 2.5, None)
    assert why == "triggered" and ex["detail"].startswith("price 97 <= stop 97.5")


def test_exit_for_signal_exit_wins_before_any_stop():
    from execution import rule_arm_sleeves as ras

    ex, why = ras._exit_for(_pos(), _sleeve_row(float("nan"), 50.0, signal="SELL"), 2.5, None)
    assert why == "signal" and ex["close_reason"] != ras.STOP_ATR_CLOSE_REASON


# ---------------------------------------------------------------------------
# F (wired). Rule-arm sleeves, post session, end to end
# ---------------------------------------------------------------------------

RA_POST = datetime(2026, 11, 25, 22, 0, tzinfo=timezone.utc)  # Wed 17:00 ET


@pytest.fixture
def ext_gate_clock(monkeypatch):
    """Point the risk gate's wall clock at the test's session instant."""
    holder = {"at": None}
    monkeypatch.setattr("execution.risk_gate._wall_clock_utc", lambda: holder["at"])
    monkeypatch.setattr("shared.market_hours.is_us_market_open_now", lambda now: False)
    return holder


def _ras_held_eee(monkeypatch, tmp_path, ext_gate_clock):
    from tests.test_paper_extended_sessions_sleeves import _ras_env

    tr, _ras, _w = _ras_env(monkeypatch, tmp_path, RA_POST)
    ext_gate_clock["at"] = RA_POST
    broker = tr._FakeBroker(tr.PRICES)
    # EEE held in arm B at 10.0; ATR 1.0 -> stop 10 - 2.5 = 7.5.
    broker.store.apply_fill(client_order_id="seed1", symbol="EEE", side="buy", qty=10.0,
                            fill_price=10.0, strategy_id=tr.sid("B"), experiment_arm="B")
    rows = tr._rows(EEE=tr._row("EEE", 10.0, sector="Energy", signal="HOLD"))
    return tr, broker, rows


def _ras_run(tr, broker, rows, book):
    return tr._run(broker, now=RA_POST, rows=rows, payload=tr._payload([], decided=RA_POST),
                   market_open=lambda _n: False, quote_book=book)


def test_rule_arm_stale_quote_stop_fills_on_the_standing_quote(monkeypatch, tmp_path, ext_gate_clock):
    tr, broker, rows = _ras_held_eee(monkeypatch, tmp_path, ext_gate_clock)
    monkeypatch.setattr(settings, "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED", True, raising=False)
    book = _book({"EEE": _quote(7.0, 7.01, RA_POST - timedelta(minutes=30))}, lambda: RA_POST)
    report = _ras_run(tr, broker, rows, book)

    assert report.ran, report.reason
    b = tr._sleeve(report, "B")
    assert {e["symbol"]: e["close_reason"] for e in b["exits"]}.get("EEE") == "stop_atr"
    (intent,) = [i for i in broker.submitted if i.symbol == "EEE"]
    assert intent.side == OrderSide.SELL and intent.ext_old_quote_exit is True
    assert intent.limit_price == pytest.approx(7.0 * (1 - EXIT_BUF / 1e4))


def test_rule_arm_stale_quote_stop_is_not_sent_with_old_quote_exits_off(
        monkeypatch, tmp_path, ext_gate_clock):
    tr, broker, rows = _ras_held_eee(monkeypatch, tmp_path, ext_gate_clock)
    monkeypatch.setattr(settings, "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED", False, raising=False)
    book = _book({"EEE": _quote(7.0, 7.01, RA_POST - timedelta(minutes=30))}, lambda: RA_POST)
    report = _ras_run(tr, broker, rows, book)

    assert report.ran, report.reason
    b = tr._sleeve(report, "B")
    eee = [o for o in b["orders"] if o["symbol"] == "EEE"]
    assert eee and eee[0]["status"] == "skipped" and eee[0]["error"] == eq.EXT_STALE_QUOTE
    assert not [i for i in broker.submitted if i.symbol == "EEE"]


def test_rule_arm_wide_but_exit_usable_quote_stop_is_sent(monkeypatch, tmp_path, ext_gate_clock):
    tr, broker, rows = _ras_held_eee(monkeypatch, tmp_path, ext_gate_clock)
    book = _book({"EEE": _quote(7.0, _ask_for_spread(7.0, 200), RA_POST - timedelta(seconds=20))},
                 lambda: RA_POST)
    report = _ras_run(tr, broker, rows, book)

    assert report.ran, report.reason
    b = tr._sleeve(report, "B")
    assert {e["symbol"]: e["close_reason"] for e in b["exits"]}.get("EEE") == "stop_atr"
    (sell,) = [i for i in broker.submitted if i.symbol == "EEE"]
    assert sell.side is OrderSide.SELL and sell.order_type is OrderType.LIMIT
    assert sell.session == "post"
    assert sell.limit_price == pytest.approx(
        7.0 * (1 - float(settings.PAPER_EXT_EXIT_LIMIT_BUFFER_BPS) / 1e4), abs=1e-9)
    assert math.isfinite(sell.limit_price)


def test_rule_arm_stop_on_stop_check_bid_is_sent_off_a_fresh_submission_bid(
        monkeypatch, tmp_path, ext_gate_clock):
    """The sleeve no longer short-cuts a NaN row Price to "not sent": the
    submission's fresh get decides. Same reachable path as main_pipeline's:
    a print usable when fetched, aged out, its prefetch refresh failed, then a
    fresh print at submission 90 s later."""
    tr, broker, rows = _ras_held_eee(monkeypatch, tmp_path, ext_gate_clock)
    clock = {"now": RA_POST - timedelta(seconds=400)}
    first_print = clock["now"] - timedelta(seconds=20)

    def _eee(n):
        if n == 1:
            return _quote(7.2, 7.21, first_print)
        if n == 2:
            return ConnectionError("blip")
        return _quote(7.1, 7.11, clock["now"] - timedelta(seconds=10))

    book = _book({"EEE": _eee}, lambda: clock["now"])
    q, why = book.get("EEE", not_before=datetime(2026, 11, 25, 21, 0, tzinfo=timezone.utc))
    assert why is None and q.bid == pytest.approx(7.2)
    clock["now"] = RA_POST
    orig = eq.fresh_exit_limit

    def _later(*a, **k):
        clock["now"] = RA_POST + timedelta(seconds=90)
        return orig(*a, **k)

    monkeypatch.setattr(eq, "fresh_exit_limit", _later)
    report = _ras_run(tr, broker, rows, book)

    assert report.ran, report.reason
    b = tr._sleeve(report, "B")
    assert {e["symbol"]: e["close_reason"] for e in b["exits"]}.get("EEE") == "stop_atr"
    assert book.calls == ["EEE", "EEE", "EEE"]
    (sell,) = [i for i in broker.submitted if i.symbol == "EEE"]
    assert sell.order_type is OrderType.LIMIT and sell.session == "post"
    assert sell.limit_price == pytest.approx(
        7.1 * (1 - float(settings.PAPER_EXT_EXIT_LIMIT_BUFFER_BPS) / 1e4), abs=1e-9)


# ------------------------------------------- review A: stop level re-checked for every extended stop
def test_stop_on_a_fill_usable_bid_is_held_when_the_submission_bid_recovered(monkeypatch):
    """A stop triggered on a fill-usable prefetch bid (95 <= stop 96) whose
    submission bid (fresh or the standing old-quote fallback) is back above
    the stop is not sent (stop_not_confirmed), as a stop-check stop is."""
    broker, telemetry_mock = _stop_env(monkeypatch)
    book = _book({"SPY": _quote(95.0, 95.05, POST_NOW - timedelta(seconds=20))}, lambda: POST_NOW)
    monkeypatch.setattr(eq, "fresh_exit_limit", lambda *a, **k: (96.9, 97.0, None))
    out: dict = {}
    _run(_hold_df(), session="post", book=book, ext_quotes_out=out)

    assert broker.submitted == []
    assert out["not_sent"] == {"SPY": "stop_not_confirmed"}
    assert any("ATR stop SPY not confirmed" in s for s in _lines(telemetry_mock.info))


def test_rule_arm_stop_on_a_fill_usable_bid_is_held_when_the_submission_bid_recovered(
        monkeypatch, tmp_path, ext_gate_clock):
    tr, broker, rows = _ras_held_eee(monkeypatch, tmp_path, ext_gate_clock)
    book = _book({"EEE": _quote(7.0, 7.01, RA_POST - timedelta(seconds=20))}, lambda: RA_POST)
    monkeypatch.setattr(eq, "fresh_exit_limit", lambda *a, **k: (7.9, 8.0, None))  # stop 7.5
    report = _ras_run(tr, broker, rows, book)

    assert report.ran, report.reason
    b = tr._sleeve(report, "B")
    eee = [o for o in b["orders"] if o["symbol"] == "EEE"]
    assert eee and eee[0]["status"] == "skipped" and eee[0]["error"] == "stop_not_confirmed"
    assert not [i for i in broker.submitted if i.symbol == "EEE"]


# ---------------------------------------------------------------------------
# G. Batch 2 review: an extended ATR stop with no finite level fails closed
#    (evaluate_atr_stop cannot produce one today; the guard is defence in depth)
# ---------------------------------------------------------------------------

def _nan_level(monkeypatch, fn_name):
    import dataclasses

    from execution import paper_entry_rules as per

    real = getattr(per, fn_name)

    if fn_name == "evaluate_atr_stops":
        def _patched(**kw):
            trig, skips = real(**kw)
            return {s: dataclasses.replace(d, stop_level=float("nan")) for s, d in trig.items()}, skips
    else:
        def _patched(**kw):
            d, why = real(**kw)
            return (None if d is None else dataclasses.replace(d, stop_level=float("nan"))), why
    monkeypatch.setattr(per, fn_name, _patched)


def test_pipeline_stop_check_stop_with_nan_level_is_not_sent(monkeypatch):
    """Same prints as the forced-refresh test that SENDS (fresh bid 94.5 below
    the stop), but the stop level is NaN: the fresh bid cannot be checked
    against it, so the stop is held (stop_not_confirmed), never sent blind."""
    broker, telemetry_mock = _stop_env(monkeypatch)
    _nan_level(monkeypatch, "evaluate_atr_stops")
    payloads = {1: _quote(95.0, 95.05, POST_NOW - timedelta(minutes=30)),
                2: _quote(94.5, 94.6, POST_NOW - timedelta(seconds=5))}
    book = _book({"SPY": lambda n: payloads.get(n, payloads[2])}, lambda: POST_NOW)
    out: dict = {}
    _run(_hold_df(), session="post", book=book, ext_quotes_out=out)

    assert broker.submitted == []
    assert out["not_sent"] == {"SPY": "stop_not_confirmed"}
    assert any("ATR stop SPY not confirmed: no finite stop level" in s for s in _lines(telemetry_mock.info))


def test_pipeline_fill_usable_stop_with_nan_level_is_not_sent(monkeypatch):
    """#1472 re-checks EVERY extended stop's level at submission. A stop
    triggered on a fill-usable bid (95 <= 96) whose level is NaN is held too,
    even with a submission bid (94.5) under the real stop."""
    broker, telemetry_mock = _stop_env(monkeypatch)
    _nan_level(monkeypatch, "evaluate_atr_stops")
    book = _book({"SPY": _quote(95.0, 95.05, POST_NOW - timedelta(seconds=20))}, lambda: POST_NOW)
    monkeypatch.setattr(eq, "fresh_exit_limit", lambda *a, **k: (94.0, 94.5, None))
    out: dict = {}
    _run(_hold_df(), session="post", book=book, ext_quotes_out=out)

    assert broker.submitted == []
    assert out["not_sent"] == {"SPY": "stop_not_confirmed"}


def test_rule_arm_stop_check_stop_with_nan_level_is_not_sent(monkeypatch, tmp_path, ext_gate_clock):
    """The sleeve twin: a stop judged on its stop-check bid whose level is
    NaN is skipped as stop_not_confirmed even with a fresh fill-usable bid."""
    tr, broker, rows = _ras_held_eee(monkeypatch, tmp_path, ext_gate_clock)
    _nan_level(monkeypatch, "evaluate_atr_stop")
    clock = {"now": RA_POST - timedelta(seconds=400)}
    first_print = clock["now"] - timedelta(seconds=20)

    def _eee(n):
        if n == 1:
            return _quote(7.2, 7.21, first_print)
        if n == 2:
            return ConnectionError("blip")
        return _quote(7.1, 7.11, clock["now"] - timedelta(seconds=10))

    book = _book({"EEE": _eee}, lambda: clock["now"])
    q, why = book.get("EEE", not_before=datetime(2026, 11, 25, 21, 0, tzinfo=timezone.utc))
    assert why is None
    clock["now"] = RA_POST
    orig = eq.fresh_exit_limit

    def _later(*a, **k):
        clock["now"] = RA_POST + timedelta(seconds=90)
        return orig(*a, **k)

    monkeypatch.setattr(eq, "fresh_exit_limit", _later)
    report = _ras_run(tr, broker, rows, book)

    assert report.ran, report.reason
    b = tr._sleeve(report, "B")
    assert {e["symbol"]: e["close_reason"] for e in b["exits"]}.get("EEE") == "stop_atr"
    eee = [o for o in b["orders"] if o["symbol"] == "EEE"]
    assert eee and eee[0]["status"] == "skipped" and eee[0]["error"] == "stop_not_confirmed"
    assert not [i for i in broker.submitted if i.symbol == "EEE"]
